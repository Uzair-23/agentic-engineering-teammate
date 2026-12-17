import type { PlanVersionRead, Task, TaskStatus } from "./api.ts";

export const PLAN_MAX_REVISIONS = 2;
export const PLAN_REVISION_COMMENT_MAX_CHARS = 2000;
export const FAST_POLL_INTERVAL_MS = 3000;
export const APPROVAL_POLL_INTERVAL_MS = 10000;

const FINAL_STAGE_NAMES = new Set<string>([
  "needs_clarification",
  "out_of_scope",
  "coding_complete",
  "failed",
  "cancelled",
]);

export function getPollIntervalMs(task: Pick<Task, "status" | "current_stage">): number | null {
  if (task.status === "AWAITING_PLAN_APPROVAL") {
    return APPROVAL_POLL_INTERVAL_MS;
  }
  if (
    task.status === "QUEUED" ||
    task.status === "ANALYZING" ||
    task.status === "PLANNING_APPROVED" ||
    task.status === "CODING"
  ) {
    if (task.current_stage && FINAL_STAGE_NAMES.has(task.current_stage)) {
      return null;
    }
    return FAST_POLL_INTERVAL_MS;
  }
  return null;
}

export function canCancelTaskStatus(status: TaskStatus): boolean {
  return (
    status === "CREATED" ||
    status === "QUEUED" ||
    status === "ANALYZING" ||
    status === "AWAITING_PLAN_APPROVAL" ||
    status === "PLANNING_APPROVED" ||
    status === "CODING"
  );
}

export function formatPlanVersionLabel(
  version: number,
  revisionRound: number,
  maxRevisions = PLAN_MAX_REVISIONS,
): string {
  return `Plan v${version} (revision ${revisionRound} of ${maxRevisions})`;
}

export function formatExpiryCountdown(
  expiresAtIso: string | null | undefined,
  nowMs: number,
): { expired: boolean; label: string } {
  if (!expiresAtIso) {
    return { expired: false, label: "No expiry set" };
  }
  const expiresMs = Date.parse(expiresAtIso);
  if (Number.isNaN(expiresMs)) {
    return { expired: false, label: "Unknown expiry" };
  }
  const diffMs = expiresMs - nowMs;
  if (diffMs <= 0) {
    return { expired: true, label: "Expired" };
  }
  const totalSeconds = Math.floor(diffMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return { expired: false, label: `${hours}h ${minutes}m ${seconds}s left` };
  }
  if (minutes > 0) {
    return { expired: false, label: `${minutes}m ${seconds}s left` };
  }
  return { expired: false, label: `${seconds}s left` };
}

export function validateRevisionComment(raw: string): {
  valid: boolean;
  trimmed: string;
  length: number;
  error: string | null;
} {
  const trimmed = raw.trim();
  const length = trimmed.length;
  if (length === 0) {
    return {
      valid: false,
      trimmed,
      length: 0,
      error: "Please describe the requested revision (1-2000 characters).",
    };
  }
  if (length > PLAN_REVISION_COMMENT_MAX_CHARS) {
    return {
      valid: false,
      trimmed,
      length,
      error: `Revision comment exceeds ${PLAN_REVISION_COMMENT_MAX_CHARS} characters (${length}).`,
    };
  }
  return { valid: true, trimmed, length, error: null };
}

export interface ApiErrorLike {
  status?: number;
  code?: string | null;
  message?: string;
  existingDecision?: string | null;
}

export function mapPlanDecisionError(err: unknown): {
  message: string;
  shouldRefresh: boolean;
} {
  if (typeof err === "object" && err !== null) {
    const apiErr = err as ApiErrorLike;
    switch (apiErr.code) {
      case "plan_changed":
        return {
          message:
            "The plan changed before your decision was recorded. Refreshing to show the latest plan.",
          shouldRefresh: true,
        };
      case "approval_expired":
        return {
          message:
            "This plan approval window has expired. No changes were applied; submit a new task run to continue.",
          shouldRefresh: true,
        };
      case "revision_limit":
        return {
          message:
            "Maximum of 2 plan revisions reached. Approve this plan, reject it, or create a narrower task.",
          shouldRefresh: true,
        };
      case "already_decided": {
        const existing = apiErr.existingDecision
          ? ` (${apiErr.existingDecision.replaceAll("_", " ")})`
          : "";
        return {
          message: `This plan was already decided${existing}. Refreshing status.`,
          shouldRefresh: true,
        };
      }
      case "invalid_revision_comment":
        return {
          message: "Revision requests require a comment between 1 and 2000 characters.",
          shouldRefresh: false,
        };
      default:
        break;
    }
    if (err instanceof Error && err.message) {
      return { message: err.message, shouldRefresh: false };
    }
  }
  return { message: "Failed to record plan decision.", shouldRefresh: false };
}

export type PlanDisplayState =
  | "awaiting_approval"
  | "approved"
  | "rejected"
  | "expired"
  | "revising"
  | "invalid"
  | "none";

export function derivePlanDisplayState(
  task: Pick<Task, "status" | "current_stage" | "failure_reason">,
  latestPlan: PlanVersionRead | null,
  nowMs: number,
): PlanDisplayState {
  if (task.status === "PLANNING_APPROVED") {
    return "approved";
  }
  if (task.status === "ANALYZING" && task.current_stage === "planning_revision") {
    return "revising";
  }
  if (task.status === "FAILED" && task.failure_reason === "PLAN_INVALID") {
    return "invalid";
  }
  if (task.status === "CANCELLED") {
    if (task.failure_reason === "PLAN_REJECTED") {
      return "rejected";
    }
    if (task.failure_reason === "APPROVAL_EXPIRED") {
      return "expired";
    }
  }
  if (task.status === "AWAITING_PLAN_APPROVAL") {
    if (latestPlan?.approval?.status === "expired") {
      return "expired";
    }
    if (latestPlan?.expires_at) {
      const expiresMs = Date.parse(latestPlan.expires_at);
      if (!Number.isNaN(expiresMs) && expiresMs <= nowMs) {
        return "expired";
      }
    }
    return "awaiting_approval";
  }
  if (latestPlan?.approval?.decision === "approved") {
    return "approved";
  }
  if (latestPlan?.approval?.decision === "rejected") {
    return "rejected";
  }
  if (latestPlan?.approval?.status === "expired") {
    return "expired";
  }
  if (latestPlan && !latestPlan.validation.valid) {
    return "invalid";
  }
  return "none";
}
