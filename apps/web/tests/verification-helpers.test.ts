import assert from "node:assert/strict";
import test from "node:test";
import {
  formatVerificationReason,
  getFailureBadgeLabel,
  shouldFetchVerification,
} from "../lib/verification-helpers.ts";

test("formatVerificationReason maps known codes to plain language", () => {
  assert.equal(
    formatVerificationReason("REPAIR_OUT_OF_SCOPE"),
    "The fix needs changes outside the approved plan.",
  );
  assert.equal(
    formatVerificationReason("DEPENDENCIES_NOT_INSTALLED"),
    "Third-party dependencies are not installed in the sandbox.",
  );
});

test("shouldFetchVerification triggers for testing/review/summary", () => {
  assert.equal(shouldFetchVerification(null), false);
  assert.equal(
    shouldFetchVerification({
      id: "1",
      repository_id: "r1",
      issue_number: 1,
      status: "TESTING",
      current_stage: "run_relevant_tests",
      failure_reason: null,
      created_by: "u1",
      idempotency_key: "k1",
      created_at: "",
      updated_at: "",
    }),
    true,
  );
});

test("getFailureBadgeLabel labels environment, flaky, pre-existing, regression", () => {
  const baseRun = {
    phase: "relevant" as const,
    command: "pytest",
    exit_code: 1,
    duration_s: 0.1,
    counts: { passed: 0, failed: 1, errors: 0, skipped: 0 },
    failures: [],
    classification: "code_failure",
    flaky: false,
    output_truncated: false,
    truncated_failures_count: 0,
  };
  assert.equal(
    getFailureBadgeLabel(
      { test_id: "t1", message: "", excerpt: "", repo_frames: [], flaky: true },
      baseRun,
    ),
    "flaky",
  );
  assert.equal(
    getFailureBadgeLabel(
      { test_id: "t1", message: "", excerpt: "", repo_frames: [], origin: "pre_existing" },
      baseRun,
    ),
    "pre-existing",
  );
  assert.equal(
    getFailureBadgeLabel(
      { test_id: "t1", message: "", excerpt: "", repo_frames: [] },
      { ...baseRun, classification: "environment_failure" },
    ),
    "environment",
  );
});
