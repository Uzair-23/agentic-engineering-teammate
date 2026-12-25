import assert from "node:assert/strict";
import test from "node:test";
import type { PullRequestRead, TaskFinalReportRead } from "../lib/api.ts";
import {
  buildPublishConfirmationText,
  canApproveFinalReview,
  describeFailureReason,
  describePartialPublishStep,
  formatReportAsMarkdown,
} from "../lib/final-review-helpers.ts";

function makePr(overrides: Partial<PullRequestRead> = {}): PullRequestRead {
  return {
    id: "pr-1",
    task_id: "task-1",
    run_id: "run-1",
    repository_id: "repo-1",
    branch_name: "agent/issue-12",
    base_sha: "a".repeat(40),
    base_branch: "main",
    commit_sha: null,
    tree_sha: null,
    pr_number: null,
    pr_node_id: null,
    pr_url: null,
    pr_state: null,
    publish_state: "PENDING",
    failure_reason: null,
    last_error: null,
    attempts: 1,
    head_modified_externally: false,
    merged_at: null,
    base_behind_by: null,
    created_at: "2026-12-25T20:00:00Z",
    updated_at: "2026-12-25T20:00:00Z",
    ...overrides,
  };
}

test("buildPublishConfirmationText states exact branch and draft PR scope", () => {
  const msg = buildPublishConfirmationText("octo-org/demo-repo");
  assert.equal(
    msg,
    "creates a branch and a DRAFT pull request in octo-org/demo-repo, merges nothing",
  );
});

test("canApproveFinalReview disables on needs_human_review or disabled writes", () => {
  assert.equal(canApproveFinalReview("ready_for_review", true).allowed, true);
  const needsHuman = canApproveFinalReview("needs_human_review", true);
  assert.equal(needsHuman.allowed, false);
  assert.ok(needsHuman.disabledReason?.includes("needs_human_review"));

  const writesOff = canApproveFinalReview("ready_for_review", false);
  assert.equal(writesOff.allowed, false);
  assert.ok(writesOff.disabledReason?.includes("GITHUB_WRITE_ENABLED=false"));
});

test("describePartialPublishStep and describeFailureReason map states clearly", () => {
  assert.equal(
    describePartialPublishStep(makePr({ publish_state: "BRANCH_CREATED" })),
    "branch created, pull request not created",
  );
  assert.equal(
    describePartialPublishStep(makePr({ publish_state: "COMMIT_CREATED" })),
    "commit created, branch and pull request not created",
  );
  assert.ok(
    describeFailureReason("GITHUB_PERMISSION_NOT_GRANTED").includes("write permissions"),
  );
});

test("formatReportAsMarkdown produces deterministic markdown summary", () => {
  const report = {
    task: {
      id: "t1",
      repository_id: "r1",
      issue_number: 12,
      issue_title: "Fix bug",
      issue_url: "https://github.com/octo/repo/issues/12",
      status: "COMPLETED",
      current_stage: "pr_created",
      failure_reason: null,
      created_at: "2026-12-25T20:00:00Z",
      updated_at: "2026-12-25T20:05:00Z",
    },
    repository: {
      id: "r1",
      installation_id: "i1",
      github_repo_id: 123,
      owner: "octo",
      name: "repo",
      default_branch: "main",
      language: "Python",
      is_private: false,
      size_kb: 100,
      archived: false,
      is_active: true,
      synced_at: null,
      created_at: "2026-12-25T19:00:00Z",
      updated_at: "2026-12-25T19:00:00Z",
    },
    investigation: null,
    plan: null,
    changes: null,
    test_runs: [],
    verification: null,
    pull_request: makePr({ pr_number: 42, pr_state: "draft", publish_state: "PR_CREATED" }),
    totals: {
      total_tokens: 1500,
      input_tokens: 1000,
      output_tokens: 400,
      reasoning_tokens: 100,
      duration_seconds: 42.5,
    },
    failures: [],
    warnings: ["Base is behind"],
  } as unknown as TaskFinalReportRead;

  const md = formatReportAsMarkdown(report);
  assert.ok(md.includes("# Task Report: #12 Fix bug"));
  assert.ok(md.includes("octo/repo"));
  assert.ok(md.includes("1500"));
  assert.ok(md.includes("42.5s"));
  assert.ok(md.includes("Base is behind"));
});
