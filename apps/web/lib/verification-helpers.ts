import type { Task, TestFailure, TestRunResult } from "@/lib/api";

const REASON_DESCRIPTIONS: Record<string, string> = {
  REPAIR_OUT_OF_SCOPE: "The fix needs changes outside the approved plan.",
  REPAIR_LIMIT_EXCEEDED: "Automated repair reached the maximum attempt limit.",
  REPAIR_NO_PROGRESS: "Automated repair made no progress on the failing tests.",
  REPAIR_REGRESSION_WORSE: "Automated repair introduced additional failing tests.",
  DEPENDENCIES_NOT_INSTALLED:
    "Third-party dependencies are not installed in the sandbox.",
  MISSING_THIRD_PARTY_DEPENDENCY:
    "A required third-party Python dependency is missing.",
  REVIEW_INCOMPLETE:
    "The diff was too large for the model budget and was trimmed before review.",
  HIGH_SEVERITY_FINDING: "Diff review flagged a verified high-severity risk.",
  OUT_OF_SCOPE_CHANGES: "Changes were detected outside the approved plan scope.",
  SECRET_DETECTED: "Potential secret or credential detected in the diff.",
  PLAN_MISMATCH: "The diff does not match the approved implementation plan.",
  BUDGET_EXHAUSTED: "Task token budget was exhausted.",
  SANDBOX_TIMEOUT: "Test execution exceeded the sandbox timeout.",
  SANDBOX_OOM: "Test execution ran out of memory in the sandbox.",
};

export function formatVerificationReason(code: string): string {
  const normalized = code.trim().toUpperCase();
  return (
    REASON_DESCRIPTIONS[normalized] ??
    code.replaceAll("_", " ").toLowerCase()
  );
}

export function shouldFetchVerification(task: Task | null): boolean {
  if (!task) {
    return false;
  }
  if (task.verification_summary) {
    return true;
  }
  return (
    task.status === "TESTING" ||
    task.status === "REVIEWING" ||
    task.status === "AWAITING_HUMAN_REVIEW" ||
    task.status === "CREATING_PR" ||
    task.status === "COMPLETED"
  );
}

export function getFailureBadgeLabel(
  failure: TestFailure,
  run: TestRunResult,
): "environment" | "flaky" | "pre-existing" | "regression" | "new test failure" {
  if (run.classification === "environment_failure") {
    return "environment";
  }
  if (failure.flaky) {
    return "flaky";
  }
  if (failure.origin === "pre_existing") {
    return "pre-existing";
  }
  if (failure.origin === "new_test_failure") {
    return "new test failure";
  }
  return "regression";
}
