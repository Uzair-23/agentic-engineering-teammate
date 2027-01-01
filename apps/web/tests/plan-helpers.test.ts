import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, type PlanVersionRead } from "../lib/api.ts";
import {
  APPROVAL_POLL_INTERVAL_MS,
  FAST_POLL_INTERVAL_MS,
  canCancelTaskStatus,
  derivePlanDisplayState,
  formatExpiryCountdown,
  formatPlanVersionLabel,
  getPollIntervalMs,
  mapPlanDecisionError,
  validateRevisionComment,
} from "../lib/plan-helpers.ts";

function makePlanVersion(overrides: Partial<PlanVersionRead> = {}): PlanVersionRead {
  return {
    artifact_id: "art-1",
    run_id: "run-1",
    version: 1,
    content_hash: "a".repeat(64),
    created_at: "2026-12-17T10:00:00Z",
    commit_sha: "c".repeat(40),
    revision_round: 0,
    plan: {
      objective: "Fix edge case",
      summary: "Guard empty string",
      steps: [
        {
          id: "step-1",
          type: "modify",
          description: "Add guard",
          files: ["src/app.py"],
        },
      ],
      files_to_change: [
        { path: "src/app.py", change: "modify", reason: "Guard empty input" },
      ],
      tests: [
        { path: "tests/test_app.py", action: "update", description: "Test empty input" },
      ],
      test_commands: ["pytest tests/test_app.py"],
      risks: [{ description: "Behavior shift", mitigation: "Add regression test" }],
      assumptions: ["Python 3.12"],
    },
    validation: {
      valid: true,
      blocking_errors: [],
      warnings: [],
      repair_attempts: 0,
    },
    warnings: [],
    expires_at: "2026-12-18T10:00:00Z",
    approval: {
      approval_id: "appr-1",
      status: "pending",
      decision: null,
      comment: null,
      decided_by: null,
      decided_at: null,
      expires_at: "2026-12-18T10:00:00Z",
      applied_at: null,
    },
    ...overrides,
  };
}

test("getPollIntervalMs polls every 10s while awaiting plan approval and 3s while analyzing", () => {
  assert.equal(
    getPollIntervalMs({ status: "AWAITING_PLAN_APPROVAL", current_stage: "await_plan_approval" }),
    APPROVAL_POLL_INTERVAL_MS,
  );
  assert.equal(
    getPollIntervalMs({ status: "ANALYZING", current_stage: "investigation_complete" }),
    FAST_POLL_INTERVAL_MS,
  );
  assert.equal(
    getPollIntervalMs({ status: "ANALYZING", current_stage: "planning_revision" }),
    FAST_POLL_INTERVAL_MS,
  );
  assert.equal(
    getPollIntervalMs({ status: "ANALYZING", current_stage: "needs_clarification" }),
    null,
  );
  assert.equal(
    getPollIntervalMs({ status: "PLANNING_APPROVED", current_stage: "planning_approved" }),
    FAST_POLL_INTERVAL_MS,
  );
  assert.equal(
    getPollIntervalMs({ status: "CODING", current_stage: "coding_complete" }),
    null,
  );
  assert.equal(
    getPollIntervalMs({ status: "CANCELLED", current_stage: "await_plan_approval" }),
    null,
  );
});

test("formatPlanVersionLabel and formatExpiryCountdown format version and countdown", () => {
  assert.equal(formatPlanVersionLabel(2, 1), "Plan v2 (revision 1 of 2)");
  const nowMs = Date.parse("2026-12-17T10:00:00Z");
  assert.deepEqual(formatExpiryCountdown("2026-12-17T11:05:10Z", nowMs), {
    expired: false,
    label: "1h 5m 10s left",
  });
  assert.deepEqual(formatExpiryCountdown("2026-12-17T09:59:59Z", nowMs), {
    expired: true,
    label: "Expired",
  });
});

test("validateRevisionComment enforces 1-2000 trimmed characters", () => {
  assert.equal(validateRevisionComment("   ").valid, false);
  assert.equal(validateRevisionComment("Please test null input").valid, true);
  assert.equal(validateRevisionComment("Please test null input").length, 22);
  assert.equal(validateRevisionComment("x".repeat(2001)).valid, false);
});

test("mapPlanDecisionError maps every backend conflict code to clear user messaging", () => {
  for (const [code, expectedRefresh] of [
    ["plan_changed", true],
    ["approval_expired", true],
    ["revision_limit", true],
    ["already_decided", true],
    ["invalid_revision_comment", false],
  ] as const) {
    const mapped = mapPlanDecisionError(new ApiError(409, "raw", code, "approved"));
    assert.equal(mapped.shouldRefresh, expectedRefresh);
    assert.ok(mapped.message.length > 10);
  }
});

test("derivePlanDisplayState distinguishes awaiting, approved, rejected, expired, and revising", () => {
  const nowMs = Date.parse("2026-12-17T12:00:00Z");
  const pendingPlan = makePlanVersion();

  assert.equal(
    derivePlanDisplayState(
      { status: "AWAITING_PLAN_APPROVAL", current_stage: "await_plan_approval", failure_reason: null },
      pendingPlan,
      nowMs,
    ),
    "awaiting_approval",
  );
  assert.equal(
    derivePlanDisplayState(
      { status: "PLANNING_APPROVED", current_stage: "planning_approved", failure_reason: null },
      pendingPlan,
      nowMs,
    ),
    "approved",
  );
  assert.equal(
    derivePlanDisplayState(
      { status: "CANCELLED", current_stage: "await_plan_approval", failure_reason: "PLAN_REJECTED" },
      pendingPlan,
      nowMs,
    ),
    "rejected",
  );
  assert.equal(
    derivePlanDisplayState(
      { status: "CANCELLED", current_stage: "await_plan_approval", failure_reason: "APPROVAL_EXPIRED" },
      pendingPlan,
      nowMs,
    ),
    "expired",
  );
  assert.equal(
    derivePlanDisplayState(
      { status: "ANALYZING", current_stage: "planning_revision", failure_reason: null },
      pendingPlan,
      nowMs,
    ),
    "revising",
  );
});

test("canCancelTaskStatus allows all non-terminal statuses and blocks terminal ones", () => {
  for (const status of [
    "CREATED",
    "QUEUED",
    "ANALYZING",
    "AWAITING_PLAN_APPROVAL",
    "PLANNING_APPROVED",
    "CODING",
    "TESTING",
    "REVIEWING",
    "AWAITING_HUMAN_REVIEW",
    "CREATING_PR",
  ] as const) {
    assert.equal(canCancelTaskStatus(status), true);
  }
  for (const status of ["COMPLETED", "FAILED", "CANCELLED"] as const) {
    assert.equal(canCancelTaskStatus(status), false);
  }
});
