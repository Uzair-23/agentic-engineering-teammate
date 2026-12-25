import type {
  PullRequestRead,
  TaskFinalReportRead,
  VerificationOutcome,
} from "@/lib/api";

const FAILURE_REASON_MESSAGES: Record<string, string> = {
  GITHUB_PERMISSION_NOT_GRANTED:
    "GitHub App installation has not accepted the required write permissions (contents:write and pull_requests:write).",
  GITHUB_RATE_LIMITED:
    "GitHub API rate limit was reached while publishing. Wait briefly and retry.",
  BRANCH_CONFLICT:
    "The target branch already exists on GitHub with different commits.",
  PR_EXISTS_CLOSED:
    "A closed pull request already exists for this branch. A human must handle it manually.",
  DRAFT_PR_UNSUPPORTED:
    "This repository or plan does not support draft pull requests.",
  PR_CREATE_FAILED:
    "Creating the draft pull request on GitHub failed.",
  BASE_COMMIT_UNAVAILABLE:
    "The base commit is no longer in the default branch history.",
  FINAL_REVIEW_REJECTED:
    "Final review was rejected by the reviewer.",
  FINAL_REVIEW_EXPIRED:
    "Final review approval window expired without a decision.",
};

export function safeHttpUrl(url: string | null | undefined): string | null {
  if (!url) {
    return null;
  }
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export function buildPublishConfirmationText(repositoryFullName: string): string {
  return `creates a branch and a DRAFT pull request in ${repositoryFullName}, merges nothing`;
}

export function canApproveFinalReview(
  verdict: VerificationOutcome,
  githubWriteEnabled: boolean,
): { allowed: boolean; disabledReason: string | null } {
  if (verdict === "needs_human_review") {
    return {
      allowed: false,
      disabledReason:
        "Approve is disabled because verification outcome is needs_human_review.",
    };
  }
  if (!githubWriteEnabled) {
    return {
      allowed: false,
      disabledReason:
        "Approve is disabled because GitHub writes are turned off (GITHUB_WRITE_ENABLED=false).",
    };
  }
  return { allowed: true, disabledReason: null };
}

export function describePartialPublishStep(pr: PullRequestRead): string {
  if (pr.publish_state === "PR_CREATED" || pr.pr_number !== null) {
    return "pull request created";
  }
  if (pr.publish_state === "BRANCH_CREATED") {
    return "branch created, pull request not created";
  }
  if (pr.publish_state === "COMMIT_CREATED") {
    return "commit created, branch and pull request not created";
  }
  if (pr.commit_sha) {
    return "commit created, branch and pull request not created";
  }
  return "no branch or pull request created yet";
}

export function describeFailureReason(reason: string | null | undefined): string {
  if (!reason) {
    return "An unexpected error occurred during publishing.";
  }
  return FAILURE_REASON_MESSAGES[reason] ?? reason;
}

export function formatReportAsMarkdown(report: TaskFinalReportRead): string {
  const { task, repository, investigation, plan, changes, test_runs, verification, pull_request, totals, failures, warnings } =
    report;
  const lines: string[] = [];
  lines.push(`# Task Report: #${task.issue_number} ${task.issue_title ?? ""}`.trim());
  lines.push("");
  lines.push(`- **Repository:** ${repository.owner}/${repository.name}`);
  lines.push(`- **Status:** ${task.status}`);
  if (task.issue_url) {
    lines.push(`- **Issue:** ${task.issue_url}`);
  }
  lines.push("");

  lines.push("## Investigation");
  if (investigation) {
    lines.push(`- **Outcome:** ${investigation.outcome}`);
    lines.push("");
    lines.push(investigation.issue_summary);
  } else {
    lines.push("No investigation report recorded.");
  }
  lines.push("");

  lines.push("## Implementation Plan");
  if (plan) {
    lines.push(`- **Version:** v${plan.version}`);
    lines.push(`- **Objective:** ${plan.plan.objective}`);
    lines.push(`- **Summary:** ${plan.plan.summary}`);
    if (plan.approved_by_login || plan.approved_at) {
      lines.push(
        `- **Approved by:** ${plan.approved_by_login ?? plan.approved_by_id ?? "unknown"} at ${plan.approved_at ?? "unknown"}`,
      );
    }
  } else {
    lines.push("No implementation plan recorded.");
  }
  lines.push("");

  lines.push("## Changes");
  if (changes) {
    lines.push(
      `${changes.files_changed} file(s) changed (+${changes.insertions}/-${changes.deletions})`,
    );
    for (const file of changes.files) {
      lines.push(`- \`${file.path}\` (+${file.insertions}/-${file.deletions})`);
    }
  } else {
    lines.push("No diff recorded.");
  }
  lines.push("");

  lines.push("## Tests");
  if (test_runs.length > 0) {
    for (const tr of test_runs) {
      lines.push(
        `- [${tr.phase}] \`${tr.command}\` — exit ${tr.exit_code} (${tr.classification}): ${tr.counts.passed} passed, ${tr.counts.failed} failed, ${tr.counts.errors} errors, ${tr.counts.skipped} skipped`,
      );
    }
  } else {
    lines.push("No test runs recorded.");
  }
  lines.push("");

  lines.push("## Verification & Review");
  if (verification) {
    lines.push(`- **Verdict:** ${verification.outcome}`);
    if (verification.review_report) {
      lines.push(`- **Review summary:** ${verification.review_report.summary}`);
    }
  } else {
    lines.push("No verification report recorded.");
  }
  lines.push("");

  lines.push("## Pull Request");
  if (pull_request) {
    lines.push(`- **State:** ${pull_request.pr_state ?? pull_request.publish_state}`);
    if (pull_request.pr_number !== null) {
      lines.push(`- **PR #:** ${pull_request.pr_number}`);
    }
    if (pull_request.pr_url) {
      lines.push(`- **URL:** ${pull_request.pr_url}`);
    }
    lines.push(`- **Branch:** ${pull_request.branch_name} -> ${pull_request.base_branch}`);
  } else {
    lines.push("No pull request created.");
  }
  lines.push("");

  lines.push("## Totals");
  lines.push(
    `- **Tokens:** ${totals.total_tokens} (input: ${totals.input_tokens}, output: ${totals.output_tokens}, reasoning: ${totals.reasoning_tokens})`,
  );
  lines.push(
    `- **Duration:** ${totals.duration_seconds !== null ? `${totals.duration_seconds.toFixed(1)}s` : "N/A"}`,
  );
  lines.push("");

  if (failures.length > 0) {
    lines.push("## Failures");
    for (const f of failures) {
      lines.push(`- ${f}`);
    }
    lines.push("");
  }

  if (warnings.length > 0) {
    lines.push("## Warnings");
    for (const w of warnings) {
      lines.push(`- ${w}`);
    }
    lines.push("");
  }

  return lines.join("\n");
}
