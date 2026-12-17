import type { Task } from "./api.ts";

export interface DiffLineEntry {
  kind: "header" | "hunk" | "add" | "remove" | "context";
  text: string;
}

export interface ParsedFileDiff {
  path: string;
  lines: DiffLineEntry[];
}

export const CODING_FAILURE_REASONS = new Set<string>([
  "SECRET_DETECTED",
  "SCOPE_VIOLATION",
  "EDIT_APPLY_FAILED",
  "SANDBOX_TIMEOUT",
  "SANDBOX_ERROR",
  "BASE_COMMIT_UNAVAILABLE",
  "CONTEXT_TOO_LARGE",
  "BUDGET_EXHAUSTED",
]);

export interface FailureAlertDetails {
  code: string;
  title: string;
  description: string;
  severity: "critical" | "warning";
}

export function describeCodingFailure(
  failureReason: string | null | undefined,
): FailureAlertDetails | null {
  if (!failureReason) {
    return null;
  }
  switch (failureReason) {
    case "SECRET_DETECTED":
      return {
        code: failureReason,
        title: "Secret scan blocked diff",
        description:
          "Potential credential or private key material was detected in added diff lines. Diff inspection halted before checks.",
        severity: "critical",
      };
    case "SCOPE_VIOLATION":
      return {
        code: failureReason,
        title: "Plan scope violation detected",
        description:
          "Proposed edits or approval state violated the approved implementation plan scope. Coding halted cleanly.",
        severity: "critical",
      };
    case "EDIT_APPLY_FAILED":
      return {
        code: failureReason,
        title: "Edit application failed",
        description:
          "Patch application could not match target code after bounded retry. Review execution logs for details.",
        severity: "warning",
      };
    case "SANDBOX_TIMEOUT":
      return {
        code: failureReason,
        title: "Sandbox execution timed out",
        description:
          "The sandbox exceeded its execution time limit and the container was destroyed.",
        severity: "warning",
      };
    case "BASE_COMMIT_UNAVAILABLE":
      return {
        code: failureReason,
        title: "Base commit unavailable",
        description:
          "A valid 40-character base commit SHA was unavailable from investigation metadata.",
        severity: "warning",
      };
    case "CONTEXT_TOO_LARGE":
      return {
        code: failureReason,
        title: "Code context exceeded request token limit",
        description:
          "Target file windows exceeded LLM_MAX_REQUEST_TOKENS even in single-file mode.",
        severity: "warning",
      };
    case "SANDBOX_ERROR":
      return {
        code: failureReason,
        title: "Sandbox execution error",
        description:
          "The isolated sandbox manager encountered an error and destroyed the workspace.",
        severity: "warning",
      };
    default:
      return null;
  }
}

export function classifyDiffLine(line: string): DiffLineEntry["kind"] {
  if (
    line.startsWith("diff --git ") ||
    line.startsWith("index ") ||
    line.startsWith("--- ") ||
    line.startsWith("+++ ")
  ) {
    return "header";
  }
  if (line.startsWith("@@")) {
    return "hunk";
  }
  if (line.startsWith("+")) {
    return "add";
  }
  if (line.startsWith("-")) {
    return "remove";
  }
  return "context";
}

function parsePathFromDiffHeader(headerLine: string): string {
  const match = /^diff --git a\/(.+?) b\/(.+)$/.exec(headerLine);
  if (match && match[2]) {
    return match[2];
  }
  return headerLine.replace(/^diff --git\s+/, "").trim() || "patch";
}

export function splitUnifiedDiffByFile(diffText: string): ParsedFileDiff[] {
  const trimmed = diffText.trim();
  if (!trimmed) {
    return [];
  }

  const normalized = diffText.replace(/\r\n/g, "\n");
  const rawLines = normalized.split("\n");
  const sections: ParsedFileDiff[] = [];
  let current: ParsedFileDiff | null = null;

  for (const line of rawLines) {
    if (line.startsWith("diff --git ")) {
      if (current) {
        sections.push(current);
      }
      current = {
        path: parsePathFromDiffHeader(line),
        lines: [{ kind: classifyDiffLine(line), text: line }],
      };
      continue;
    }

    if (!current) {
      current = {
        path: "patch",
        lines: [],
      };
    }
    current.lines.push({ kind: classifyDiffLine(line), text: line });
  }

  if (current) {
    sections.push(current);
  }
  return sections;
}

export function shouldFetchCodingArtifacts(
  task: Pick<Task, "status" | "current_stage" | "failure_reason" | "coding_summary">,
): boolean {
  if (task.coding_summary !== undefined && task.coding_summary !== null) {
    return true;
  }
  if (
    task.status === "PLANNING_APPROVED" ||
    task.status === "CODING" ||
    task.status === "TESTING" ||
    task.status === "REVIEWING" ||
    task.status === "AWAITING_HUMAN_REVIEW" ||
    task.status === "CREATING_PR" ||
    task.status === "COMPLETED"
  ) {
    return true;
  }
  if (task.current_stage === "coding_complete") {
    return true;
  }
  if (task.failure_reason && CODING_FAILURE_REASONS.has(task.failure_reason)) {
    return true;
  }
  return false;
}

export function formatDurationMs(durationMs: number | null | undefined): string {
  if (durationMs === null || durationMs === undefined || !Number.isFinite(durationMs)) {
    return "—";
  }
  if (durationMs < 1000) {
    return `${Math.round(durationMs)}ms`;
  }
  return `${(durationMs / 1000).toFixed(2)}s`;
}
