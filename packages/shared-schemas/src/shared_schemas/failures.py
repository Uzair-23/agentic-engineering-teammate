from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

WhoCanAct = Literal["user", "system", "admin"]


class FailureReason(StrEnum):
    """Canonical failure and cancellation reason codes across API, worker, and docs."""

    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    APPROVAL_NOT_FOUND = "approval_not_found"
    BASE_COMMIT_UNAVAILABLE = "BASE_COMMIT_UNAVAILABLE"
    BRANCH_CONFLICT = "BRANCH_CONFLICT"
    BRANCH_PUSH_FAILED = "branch_push_failed"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    CANCELLED_BY_USER = "cancelled_by_user"
    CHECKPOINT_NOT_FOUND = "checkpoint_not_found"
    CONFIGURATION_ERROR = "configuration_error"
    CONTEXT_TOO_LARGE = "CONTEXT_TOO_LARGE"
    DEAD_LETTERED = "DEAD_LETTERED"
    DRAFT_PR_UNSUPPORTED = "DRAFT_PR_UNSUPPORTED"
    EDIT_APPLY_FAILED = "EDIT_APPLY_FAILED"
    FINAL_REVIEW_EXPIRED = "FINAL_REVIEW_EXPIRED"
    FINAL_REVIEW_REJECTED = "FINAL_REVIEW_REJECTED"
    GITHUB_PERMISSION_NOT_GRANTED = "GITHUB_PERMISSION_NOT_GRANTED"
    GITHUB_RATE_LIMITED = "GITHUB_RATE_LIMITED"
    GITHUB_WRITE_DISABLED = "GITHUB_WRITE_DISABLED"
    INVALID_RESUME_STATE = "invalid_resume_state"
    MISSING_ISSUE_SNAPSHOT = "missing_issue_snapshot"
    PLAN_INVALID = "PLAN_INVALID"
    PLAN_REJECTED = "PLAN_REJECTED"
    PR_CREATE_FAILED = "PR_CREATE_FAILED"
    PR_CREATION_FAILED = "pr_creation_failed"
    PR_EXISTS_CLOSED = "PR_EXISTS_CLOSED"
    PROVIDER_ERROR = "provider_error"
    REPAIR_LIMIT_EXCEEDED = "repair_limit_exceeded"
    REPAIR_OUT_OF_SCOPE = "REPAIR_OUT_OF_SCOPE"
    REPOSITORY_NOT_FOUND = "repository_not_found"
    REVISION_LIMIT_EXCEEDED = "revision_limit_exceeded"
    RUN_STUCK = "RUN_STUCK"
    SANDBOX_ERROR = "SANDBOX_ERROR"
    SANDBOX_STATE_MISMATCH = "SANDBOX_STATE_MISMATCH"
    SANDBOX_TIMEOUT = "SANDBOX_TIMEOUT"
    SCOPE_VIOLATION = "SCOPE_VIOLATION"
    SECRET_DETECTED = "SECRET_DETECTED"
    TASK_NOT_FOUND = "task_not_found"
    TASK_TIMEOUT = "TASK_TIMEOUT"
    TEST_ENVIRONMENT_FAILURE = "test_environment_failure"
    UNSUPPORTED_TASK = "unsupported_task"
    UNSUPPORTED_TEST_FRAMEWORK = "UNSUPPORTED_TEST_FRAMEWORK"
    WORKER_INTERRUPTED = "worker_interrupted"


class FailureReasonInfo(BaseModel):
    """Human-readable metadata and recovery guidance for a failure reason."""

    code: FailureReason
    title: str = Field(min_length=1)
    plain_language_explanation: str = Field(min_length=1)
    recommended_next_action: str = Field(min_length=1)
    retryable: bool
    who_can_act: WhoCanAct


FAILURE_REASON_CATALOG: dict[FailureReason, FailureReasonInfo] = {
    FailureReason.APPROVAL_EXPIRED: FailureReasonInfo(
        code=FailureReason.APPROVAL_EXPIRED,
        title="Plan Approval Expired",
        plain_language_explanation=(
            "The pending plan approval window elapsed before a decision was recorded."
        ),
        recommended_next_action="Submit a new task for the issue if you still want to proceed.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.APPROVAL_NOT_FOUND: FailureReasonInfo(
        code=FailureReason.APPROVAL_NOT_FOUND,
        title="Approval Record Not Found",
        plain_language_explanation=(
            "The referenced approval record could not be found for this run."
        ),
        recommended_next_action="Refresh the task page or start a new task run.",
        retryable=False,
        who_can_act="system",
    ),
    FailureReason.BASE_COMMIT_UNAVAILABLE: FailureReasonInfo(
        code=FailureReason.BASE_COMMIT_UNAVAILABLE,
        title="Base Commit Unavailable",
        plain_language_explanation=(
            "The base commit SHA or branch head is no longer available on the remote repository."
        ),
        recommended_next_action="Verify the repository branch exists and start a new task run.",
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.BRANCH_CONFLICT: FailureReasonInfo(
        code=FailureReason.BRANCH_CONFLICT,
        title="Branch Name Conflict",
        plain_language_explanation=(
            "A branch with the target name already exists or diverged on GitHub."
        ),
        recommended_next_action=(
            "Delete or rename the conflicting branch on GitHub, then retry PR creation."
        ),
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.BRANCH_PUSH_FAILED: FailureReasonInfo(
        code=FailureReason.BRANCH_PUSH_FAILED,
        title="Branch Push Failed",
        plain_language_explanation=(
            "Pushing the task branch to GitHub failed due to permissions, "
            "conflict, or network error."
        ),
        recommended_next_action="Check GitHub App permissions and retry PR creation.",
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.BUDGET_EXHAUSTED: FailureReasonInfo(
        code=FailureReason.BUDGET_EXHAUSTED,
        title="Token Budget Exhausted",
        plain_language_explanation=(
            "The task reached its configured per-run or per-node LLM token budget."
        ),
        recommended_next_action=(
            "Narrow the issue scope or increase the task token budget, then start a new run."
        ),
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.CANCELLED_BY_USER: FailureReasonInfo(
        code=FailureReason.CANCELLED_BY_USER,
        title="Cancelled by User",
        plain_language_explanation="You cancelled this task before completion.",
        recommended_next_action="No action needed; start a new task if you want to try again.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.CHECKPOINT_NOT_FOUND: FailureReasonInfo(
        code=FailureReason.CHECKPOINT_NOT_FOUND,
        title="Workflow Checkpoint Missing",
        plain_language_explanation=(
            "The durable workflow checkpoint needed to resume this task could not be found."
        ),
        recommended_next_action="Start a new task run for this issue.",
        retryable=False,
        who_can_act="system",
    ),
    FailureReason.CONFIGURATION_ERROR: FailureReasonInfo(
        code=FailureReason.CONFIGURATION_ERROR,
        title="Service Configuration Error",
        plain_language_explanation=(
            "A required server, GitHub App, or LLM configuration setting is missing or invalid."
        ),
        recommended_next_action="Contact an administrator to fix the service configuration.",
        retryable=False,
        who_can_act="admin",
    ),
    FailureReason.CONTEXT_TOO_LARGE: FailureReasonInfo(
        code=FailureReason.CONTEXT_TOO_LARGE,
        title="Model Context Too Large",
        plain_language_explanation=(
            "The prompt or target file context exceeded the maximum allowed request token limit."
        ),
        recommended_next_action="Break the issue into smaller, more focused tasks.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.DRAFT_PR_UNSUPPORTED: FailureReasonInfo(
        code=FailureReason.DRAFT_PR_UNSUPPORTED,
        title="Draft Pull Requests Unsupported",
        plain_language_explanation=(
            "The target GitHub repository or plan does not support draft pull requests."
        ),
        recommended_next_action=(
            "Enable draft pull requests on the repository or upgrade the GitHub plan, then retry."
        ),
        retryable=True,
        who_can_act="admin",
    ),
    FailureReason.EDIT_APPLY_FAILED: FailureReasonInfo(
        code=FailureReason.EDIT_APPLY_FAILED,
        title="Code Edit Failed to Apply",
        plain_language_explanation=(
            "A generated patch could not be cleanly applied to the workspace files."
        ),
        recommended_next_action="Start a new task run or refine the issue details.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.FINAL_REVIEW_EXPIRED: FailureReasonInfo(
        code=FailureReason.FINAL_REVIEW_EXPIRED,
        title="Final Review Expired",
        plain_language_explanation=(
            "The final human review window elapsed before PR creation was authorized."
        ),
        recommended_next_action="Start a new task if you still want to generate a PR.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.FINAL_REVIEW_REJECTED: FailureReasonInfo(
        code=FailureReason.FINAL_REVIEW_REJECTED,
        title="Final Review Rejected",
        plain_language_explanation=(
            "The proposed diff and test results were rejected during final human review."
        ),
        recommended_next_action="Refine the issue or requirements and submit a new task.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.GITHUB_PERMISSION_NOT_GRANTED: FailureReasonInfo(
        code=FailureReason.GITHUB_PERMISSION_NOT_GRANTED,
        title="GitHub Write Permission Missing",
        plain_language_explanation=(
            "The GitHub App installation lacks contents:write or pull_requests:write permission."
        ),
        recommended_next_action=(
            "Grant Contents and Pull Requests write permissions to the GitHub App "
            "and retry PR creation."
        ),
        retryable=True,
        who_can_act="admin",
    ),
    FailureReason.GITHUB_RATE_LIMITED: FailureReasonInfo(
        code=FailureReason.GITHUB_RATE_LIMITED,
        title="GitHub API Rate Limited",
        plain_language_explanation=(
            "GitHub temporarily rate-limited API requests during publishing."
        ),
        recommended_next_action="Wait a few minutes and click Retry PR Creation.",
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.GITHUB_WRITE_DISABLED: FailureReasonInfo(
        code=FailureReason.GITHUB_WRITE_DISABLED,
        title="GitHub Write Disabled",
        plain_language_explanation=(
            "GitHub write operations are disabled by the server GITHUB_WRITE_ENABLED kill switch."
        ),
        recommended_next_action="Ask an administrator to enable GITHUB_WRITE_ENABLED, then retry.",
        retryable=True,
        who_can_act="admin",
    ),
    FailureReason.INVALID_RESUME_STATE: FailureReasonInfo(
        code=FailureReason.INVALID_RESUME_STATE,
        title="Invalid Resume State",
        plain_language_explanation=(
            "The task or approval state was not valid for resuming workflow execution."
        ),
        recommended_next_action="Refresh the task page or submit a new task.",
        retryable=False,
        who_can_act="system",
    ),
    FailureReason.MISSING_ISSUE_SNAPSHOT: FailureReasonInfo(
        code=FailureReason.MISSING_ISSUE_SNAPSHOT,
        title="Missing Issue Snapshot",
        plain_language_explanation="The stored issue snapshot artifact could not be loaded.",
        recommended_next_action="Start a new task for the issue.",
        retryable=False,
        who_can_act="system",
    ),
    FailureReason.PLAN_INVALID: FailureReasonInfo(
        code=FailureReason.PLAN_INVALID,
        title="Generated Plan Invalid",
        plain_language_explanation=(
            "The generated implementation plan failed path, scope, or test command validation."
        ),
        recommended_next_action="Clarify the issue description and submit a new task.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.PLAN_REJECTED: FailureReasonInfo(
        code=FailureReason.PLAN_REJECTED,
        title="Plan Rejected",
        plain_language_explanation="You rejected the proposed implementation plan.",
        recommended_next_action="Adjust the issue description if needed and start a new task.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.PR_CREATE_FAILED: FailureReasonInfo(
        code=FailureReason.PR_CREATE_FAILED,
        title="Pull Request Creation Failed",
        plain_language_explanation=(
            "The branch was pushed, but creating the draft pull request on GitHub failed."
        ),
        recommended_next_action=(
            "Retry PR creation; the existing branch will be reused idempotently."
        ),
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.PR_CREATION_FAILED: FailureReasonInfo(
        code=FailureReason.PR_CREATION_FAILED,
        title="Pull Request Creation Failed",
        plain_language_explanation=(
            "The branch was pushed, but creating the draft pull request on GitHub failed."
        ),
        recommended_next_action=(
            "Retry PR creation; the existing branch will be reused idempotently."
        ),
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.PR_EXISTS_CLOSED: FailureReasonInfo(
        code=FailureReason.PR_EXISTS_CLOSED,
        title="Closed Pull Request Exists",
        plain_language_explanation=(
            "A closed pull request already exists for this task branch; "
            "closed PRs are never reopened."
        ),
        recommended_next_action="Start a new task run to create a fresh branch and draft PR.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.PROVIDER_ERROR: FailureReasonInfo(
        code=FailureReason.PROVIDER_ERROR,
        title="LLM Provider Error",
        plain_language_explanation=(
            "The hosted LLM provider returned an error or timed out after bounded retries."
        ),
        recommended_next_action="Wait briefly and start a new task, or check provider status/keys.",
        retryable=True,
        who_can_act="system",
    ),
    FailureReason.REPAIR_LIMIT_EXCEEDED: FailureReasonInfo(
        code=FailureReason.REPAIR_LIMIT_EXCEEDED,
        title="Repair Attempt Limit Reached",
        plain_language_explanation=(
            "Tests still failed after using the maximum number of automated repair attempts."
        ),
        recommended_next_action=(
            "Review the diff and test logs, then refine the issue or fix manually."
        ),
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.REPAIR_OUT_OF_SCOPE: FailureReasonInfo(
        code=FailureReason.REPAIR_OUT_OF_SCOPE,
        title="Repair Requires Out-of-Scope Changes",
        plain_language_explanation=(
            "Fixing the test failure requires modifying files outside the approved plan."
        ),
        recommended_next_action="Review the failure and submit a new task with an updated scope.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.REPOSITORY_NOT_FOUND: FailureReasonInfo(
        code=FailureReason.REPOSITORY_NOT_FOUND,
        title="Repository Not Found",
        plain_language_explanation=(
            "The target repository could not be found or is no longer connected."
        ),
        recommended_next_action="Verify the repository connection and GitHub App installation.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.REVISION_LIMIT_EXCEEDED: FailureReasonInfo(
        code=FailureReason.REVISION_LIMIT_EXCEEDED,
        title="Plan Revision Limit Reached",
        plain_language_explanation="The maximum number of plan revisions for this run was reached.",
        recommended_next_action="Approve or reject the current plan, or start a new task.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.SANDBOX_ERROR: FailureReasonInfo(
        code=FailureReason.SANDBOX_ERROR,
        title="Sandbox Execution Error",
        plain_language_explanation=(
            "The isolated Docker sandbox encountered an internal or lifecycle error."
        ),
        recommended_next_action="Start a new task run; contact an administrator if it persists.",
        retryable=True,
        who_can_act="system",
    ),
    FailureReason.SANDBOX_STATE_MISMATCH: FailureReasonInfo(
        code=FailureReason.SANDBOX_STATE_MISMATCH,
        title="Sandbox State Mismatch",
        plain_language_explanation=(
            "The sandbox container was missing or in an unexpected state when resumed."
        ),
        recommended_next_action="Start a new task run to provision a fresh sandbox.",
        retryable=True,
        who_can_act="system",
    ),
    FailureReason.SANDBOX_TIMEOUT: FailureReasonInfo(
        code=FailureReason.SANDBOX_TIMEOUT,
        title="Sandbox Command Timeout",
        plain_language_explanation=(
            "A sandbox operation or pytest run exceeded its configured time limit."
        ),
        recommended_next_action="Narrow the test or issue scope and submit a new task.",
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.SCOPE_VIOLATION: FailureReasonInfo(
        code=FailureReason.SCOPE_VIOLATION,
        title="Approved Scope Violation",
        plain_language_explanation=(
            "A proposed edit targeted files or paths outside the approved implementation plan."
        ),
        recommended_next_action="Submit a new task with a clearer issue description.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.SECRET_DETECTED: FailureReasonInfo(
        code=FailureReason.SECRET_DETECTED,
        title="Potential Secret Detected in Diff",
        plain_language_explanation=(
            "Pre-push secret scanning detected potential credentials or tokens in the diff."
        ),
        recommended_next_action="Inspect the flagged location and ensure no secrets are committed.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.TASK_NOT_FOUND: FailureReasonInfo(
        code=FailureReason.TASK_NOT_FOUND,
        title="Task Not Found",
        plain_language_explanation="The requested task record could not be found.",
        recommended_next_action="Return to the dashboard and select an active task.",
        retryable=False,
        who_can_act="system",
    ),
    FailureReason.TEST_ENVIRONMENT_FAILURE: FailureReasonInfo(
        code=FailureReason.TEST_ENVIRONMENT_FAILURE,
        title="Test Environment Failure",
        plain_language_explanation=(
            "Tests failed due to missing offline dependencies, network access, "
            "or environment setup."
        ),
        recommended_next_action=(
            "Ensure the repository runs pytest offline without secrets, then start a new task."
        ),
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.UNSUPPORTED_TASK: FailureReasonInfo(
        code=FailureReason.UNSUPPORTED_TASK,
        title="Unsupported Repository or Issue",
        plain_language_explanation=(
            "The repository or issue is outside MVP scope "
            "(Python + pytest only, size/security limits)."
        ),
        recommended_next_action="Review the rejection reason and ensure the task meets MVP scope.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.UNSUPPORTED_TEST_FRAMEWORK: FailureReasonInfo(
        code=FailureReason.UNSUPPORTED_TEST_FRAMEWORK,
        title="Unsupported Test Framework",
        plain_language_explanation=(
            "No supported pytest test suite was detected in this repository."
        ),
        recommended_next_action="Configure pytest for the repository before running tasks.",
        retryable=False,
        who_can_act="user",
    ),
    FailureReason.WORKER_INTERRUPTED: FailureReasonInfo(
        code=FailureReason.WORKER_INTERRUPTED,
        title="Worker Interrupted",
        plain_language_explanation=(
            "The background worker was interrupted or lost before completing the stage."
        ),
        recommended_next_action="Start a new task run or wait for automatic recovery if available.",
        retryable=True,
        who_can_act="system",
    ),
    FailureReason.RUN_STUCK: FailureReasonInfo(
        code=FailureReason.RUN_STUCK,
        title="Run Stuck",
        plain_language_explanation=(
            "The background task run stopped reporting heartbeats or events for too long "
            "and could not be recovered."
        ),
        recommended_next_action=(
            "Start a new task run or inspect worker logs for the stalled stage."
        ),
        retryable=True,
        who_can_act="user",
    ),
    FailureReason.DEAD_LETTERED: FailureReasonInfo(
        code=FailureReason.DEAD_LETTERED,
        title="Dead-Lettered Job",
        plain_language_explanation=(
            "The background job exceeded its maximum delivery retries and was moved "
            "to the dead-letter queue."
        ),
        recommended_next_action=(
            "Ask an administrator to inspect the dead-letter record and start a new task run."
        ),
        retryable=True,
        who_can_act="admin",
    ),
    FailureReason.TASK_TIMEOUT: FailureReasonInfo(
        code=FailureReason.TASK_TIMEOUT,
        title="Task Wall-Clock Timeout",
        plain_language_explanation=(
            "The task exceeded its maximum active execution time limit (excluding human wait time)."
        ),
        recommended_next_action="Start a new task run or break the issue into smaller scope.",
        retryable=True,
        who_can_act="user",
    ),
}


def get_failure_reason_catalog() -> list[FailureReasonInfo]:
    """Return all failure reason catalog entries ordered by code."""
    return [FAILURE_REASON_CATALOG[reason] for reason in sorted(FAILURE_REASON_CATALOG, key=str)]
