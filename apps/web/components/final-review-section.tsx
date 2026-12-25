"use client";

import { useState } from "react";
import type {
  ApiFinalReviewDecision,
  FinalReviewRead,
  PRState,
  PullRequestRead,
  Task,
} from "@/lib/api";
import {
  buildPublishConfirmationText,
  canApproveFinalReview,
  describeFailureReason,
  describePartialPublishStep,
  safeHttpUrl,
} from "@/lib/final-review-helpers";

interface FinalReviewSectionProps {
  task: Task;
  finalReview: FinalReviewRead | null;
  finalReviewLoading: boolean;
  finalReviewError: string | null;
  pullRequest: PullRequestRead | null;
  pullRequestLoading: boolean;
  pullRequestError: string | null;
  submittingDecision: ApiFinalReviewDecision | null;
  decisionError: string | null;
  refreshingPr: boolean;
  retryingPr: boolean;
  prActionError: string | null;
  onRetryLoadFinalReview: () => void;
  onSubmitDecision: (
    decision: ApiFinalReviewDecision,
    review: FinalReviewRead,
    comment: string | null,
  ) => Promise<void>;
  onRefreshPullRequest: () => Promise<void>;
  onRetryPullRequest: () => Promise<void>;
}

const PR_STATE_BADGES: Record<PRState, string> = {
  draft: "border-zinc-600 bg-zinc-800 text-zinc-200",
  open: "border-emerald-500/40 bg-emerald-950/50 text-emerald-300",
  closed: "border-rose-500/40 bg-rose-950/50 text-rose-300",
  merged: "border-purple-500/40 bg-purple-950/50 text-purple-300",
};

export function FinalReviewSection({
  task,
  finalReview,
  finalReviewLoading,
  finalReviewError,
  pullRequest,
  pullRequestLoading,
  pullRequestError,
  submittingDecision,
  decisionError,
  refreshingPr,
  retryingPr,
  prActionError,
  onRetryLoadFinalReview,
  onSubmitDecision,
  onRefreshPullRequest,
  onRetryPullRequest,
}: FinalReviewSectionProps) {
  const [comment, setComment] = useState<string>("");
  const [confirmOpen, setConfirmOpen] = useState<boolean>(false);

  const showFinalReview = task.status === "AWAITING_HUMAN_REVIEW";
  const hasCreatedPr =
    pullRequest !== null &&
    (pullRequest.pr_number !== null || pullRequest.publish_state === "PR_CREATED");
  const hasPartialFailure =
    pullRequest !== null &&
    !hasCreatedPr &&
    (pullRequest.publish_state === "FAILED" ||
      pullRequest.failure_reason !== null ||
      (task.status === "CREATING_PR" &&
        task.current_stage === "pr_retry_available"));

  if (
    !showFinalReview &&
    !hasCreatedPr &&
    !hasPartialFailure &&
    !pullRequestLoading &&
    !pullRequestError
  ) {
    return null;
  }

  const prHref = pullRequest?.pr_url ? safeHttpUrl(pullRequest.pr_url) : null;
  const approveCheck = finalReview
    ? canApproveFinalReview(finalReview.verdict, finalReview.github_write_enabled)
    : { allowed: false, disabledReason: null };

  async function handleConfirmApprove() {
    if (!finalReview) {
      return;
    }
    setConfirmOpen(false);
    await onSubmitDecision("approve", finalReview, comment.trim() || null);
  }

  return (
    <div className="space-y-6">
      {showFinalReview && (
        <section className="rounded-lg border border-indigo-500/40 bg-zinc-900/80 p-6">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-lg font-semibold text-zinc-100">
              Final Review &amp; Draft PR Authorization
            </h2>
            {finalReview && (
              <span
                className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                  finalReview.verdict === "ready_for_review"
                    ? "border-emerald-500/40 bg-emerald-950/40 text-emerald-300"
                    : "border-amber-500/40 bg-amber-950/40 text-amber-200"
                }`}
              >
                {finalReview.verdict}
              </span>
            )}
          </div>

          {finalReviewLoading && !finalReview ? (
            <div className="mt-4 h-24 animate-pulse rounded border border-zinc-800 bg-zinc-950/60" />
          ) : finalReviewError ? (
            <div className="mt-4 rounded border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
              <p>{finalReviewError}</p>
              <button
                type="button"
                onClick={onRetryLoadFinalReview}
                className="mt-2 rounded border border-zinc-700 bg-zinc-900 px-3 py-1 text-xs font-medium text-zinc-100 hover:bg-zinc-800"
              >
                Retry loading final review
              </button>
            </div>
          ) : !finalReview ? (
            <p className="mt-4 text-sm text-zinc-400">
              No final review data available yet.
            </p>
          ) : (
            <div className="mt-4 space-y-4">
              {finalReview.reasons.length > 0 && (
                <div className="rounded border border-zinc-800 bg-zinc-950/60 p-3">
                  <div className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                    Verdict Reasons
                  </div>
                  <ul className="mt-1.5 list-disc space-y-1 pl-5 text-sm text-zinc-200">
                    {finalReview.reasons.map((reason, idx) => (
                      <li key={idx}>{reason}</li>
                    ))}
                  </ul>
                </div>
              )}

              {finalReview.publish_warnings.length > 0 && (
                <div className="rounded border border-amber-500/40 bg-amber-950/30 p-3">
                  <div className="text-xs font-semibold uppercase tracking-wide text-amber-200">
                    Publish Warnings
                  </div>
                  <ul className="mt-1.5 list-disc space-y-1 pl-5 text-sm text-amber-100">
                    {finalReview.publish_warnings.map((warning, idx) => (
                      <li key={idx}>{warning}</li>
                    ))}
                  </ul>
                </div>
              )}

              <div className="rounded border border-zinc-800 bg-zinc-950/80 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-zinc-400">
                  <span className="font-semibold uppercase tracking-wide">
                    Draft PR Preview (Plain Text)
                  </span>
                  <span className="font-mono">
                    {finalReview.pr_preview.branch_name} &rarr;{" "}
                    {finalReview.pr_preview.base_branch}
                  </span>
                </div>
                <div className="mt-2 rounded border border-zinc-800 bg-zinc-900/70 px-3 py-2 font-mono text-sm text-zinc-100">
                  {finalReview.pr_preview.title}
                </div>
                <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap rounded border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-zinc-300">
                  {finalReview.pr_preview.body}
                </pre>
              </div>

              <div>
                <label
                  htmlFor="final-review-comment"
                  className="block text-xs font-medium text-zinc-400"
                >
                  Reviewer comment (optional)
                </label>
                <textarea
                  id="final-review-comment"
                  rows={2}
                  value={comment}
                  onChange={(e) => setComment(e.target.value)}
                  placeholder="Optional note for approval or rejection..."
                  className="mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder-zinc-500 focus:border-indigo-500 focus:outline-none"
                />
              </div>

              {!approveCheck.allowed && approveCheck.disabledReason && (
                <div className="rounded border border-amber-500/40 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
                  {approveCheck.disabledReason}
                </div>
              )}

              {decisionError && (
                <div className="rounded border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-sm text-rose-200">
                  {decisionError}
                </div>
              )}

              <div className="flex flex-wrap items-center gap-3">
                <button
                  type="button"
                  disabled={!approveCheck.allowed || submittingDecision !== null}
                  onClick={() => setConfirmOpen(true)}
                  className="rounded bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {submittingDecision === "approve"
                    ? "Approving..."
                    : "Approve and create draft PR"}
                </button>
                <button
                  type="button"
                  disabled={submittingDecision !== null}
                  onClick={() =>
                    void onSubmitDecision(
                      "reject",
                      finalReview,
                      comment.trim() || null,
                    )
                  }
                  className="rounded border border-rose-500/50 bg-rose-950/40 px-4 py-2 text-sm font-medium text-rose-200 hover:bg-rose-900/50 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {submittingDecision === "reject" ? "Rejecting..." : "Reject"}
                </button>
              </div>

              {confirmOpen && (
                <div
                  role="dialog"
                  aria-modal="true"
                  aria-labelledby="confirm-publish-title"
                  className="rounded-lg border border-emerald-500/50 bg-zinc-950 p-4"
                >
                  <h3
                    id="confirm-publish-title"
                    className="text-sm font-semibold text-zinc-100"
                  >
                    Confirm Draft Pull Request Creation
                  </h3>
                  <p className="mt-1 text-sm text-zinc-300">
                    Proceeding{" "}
                    {buildPublishConfirmationText(
                      finalReview.pr_preview.repository_full_name,
                    )}
                    .
                  </p>
                  <div className="mt-3 flex gap-2">
                    <button
                      type="button"
                      onClick={() => void handleConfirmApprove()}
                      className="rounded bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
                    >
                      Confirm
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmOpen(false)}
                      className="rounded border border-zinc-700 px-3 py-1.5 text-xs font-medium text-zinc-300 hover:bg-zinc-900"
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {pullRequestLoading && !pullRequest && (
        <div className="h-24 animate-pulse rounded-lg border border-zinc-800 bg-zinc-900/60 p-6" />
      )}

      {pullRequestError && !pullRequest && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
          {pullRequestError}
        </div>
      )}

      {hasCreatedPr && pullRequest && (
        <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-3">
              <h2 className="text-lg font-semibold text-zinc-100">
                Pull Request #{pullRequest.pr_number}
              </h2>
              {pullRequest.pr_state && (
                <span
                  className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${PR_STATE_BADGES[pullRequest.pr_state]}`}
                >
                  {pullRequest.pr_state}
                </span>
              )}
            </div>
            <div className="flex items-center gap-2">
              {prHref && (
                <a
                  href={prHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="rounded border border-sky-500/40 bg-sky-950/30 px-3 py-1.5 text-xs font-medium text-sky-300 hover:bg-sky-900/40"
                >
                  Open on GitHub
                </a>
              )}
              <button
                type="button"
                disabled={refreshingPr}
                onClick={() => void onRefreshPullRequest()}
                className="rounded border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-200 hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {refreshingPr ? "Refreshing..." : "Refresh"}
              </button>
            </div>
          </div>

          <div className="mt-4 grid gap-3 text-xs text-zinc-300 sm:grid-cols-3">
            <div>
              <span className="text-zinc-400">Branch: </span>
              <code className="font-mono text-zinc-100">
                {pullRequest.branch_name}
              </code>
            </div>
            <div>
              <span className="text-zinc-400">Base: </span>
              <code className="font-mono text-zinc-100">
                {pullRequest.base_branch}
              </code>
            </div>
            <div>
              <span className="text-zinc-400">Commit: </span>
              <code className="font-mono text-zinc-100">
                {pullRequest.commit_sha ? pullRequest.commit_sha.slice(0, 12) : "—"}
              </code>
            </div>
          </div>

          {pullRequest.base_behind_by !== null && pullRequest.base_behind_by > 0 && (
            <div className="mt-3 rounded border border-amber-500/40 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
              base is {pullRequest.base_behind_by} commits behind
            </div>
          )}

          {pullRequest.head_modified_externally && (
            <div className="mt-3 rounded border border-amber-500/40 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
              Warning: branch modified externally on GitHub.
            </div>
          )}

          {prActionError && (
            <div className="mt-3 rounded border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-xs text-rose-200">
              {prActionError}
            </div>
          )}
        </section>
      )}

      {hasPartialFailure && pullRequest && (
        <section className="rounded-lg border border-rose-500/40 bg-rose-950/20 p-6">
          <h2 className="text-base font-semibold text-rose-200">
            Pull Request Publishing Incomplete
          </h2>
          <p className="mt-2 text-sm text-zinc-200">
            <span className="font-semibold">Progress: </span>
            {describePartialPublishStep(pullRequest)}
          </p>
          <p className="mt-1 text-sm text-rose-200">
            <span className="font-semibold">Reason: </span>
            {describeFailureReason(pullRequest.failure_reason)}
          </p>
          {pullRequest.last_error && (
            <p className="mt-1 font-mono text-xs text-zinc-400">
              {pullRequest.last_error}
            </p>
          )}
          {prActionError && (
            <div className="mt-3 rounded border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-xs text-rose-200">
              {prActionError}
            </div>
          )}
          <div className="mt-4">
            <button
              type="button"
              disabled={retryingPr}
              onClick={() => void onRetryPullRequest()}
              className="rounded border border-amber-500/50 bg-amber-950/40 px-4 py-2 text-xs font-medium text-amber-100 hover:bg-amber-900/50 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {retryingPr ? "Retrying..." : "Retry"}
            </button>
          </div>
        </section>
      )}
    </div>
  );
}
