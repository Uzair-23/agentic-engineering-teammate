"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ActionNeededBanner,
  type ActionBannerTargetTab,
} from "@/components/action-needed-banner";
import { CodingReviewSection } from "@/components/coding-review-section";
import { FailureExplanation } from "@/components/failure-explanation";
import { FinalReviewSection } from "@/components/final-review-section";
import { LiveStatusPill } from "@/components/live-status-pill";
import { PlanReviewSection } from "@/components/plan-review-section";
import { StatusBadge } from "@/components/status-badge";
import { TaskFailurePanel } from "@/components/task-failure-panel";
import { TaskLogsPanel } from "@/components/task-logs-panel";
import {
  parseTaskTabHash,
  TaskTabs,
  type TaskTabDefinition,
  type TaskTabId,
} from "@/components/task-tabs";
import { TaskTimeline } from "@/components/task-timeline";
import { TaskUsagePanel } from "@/components/task-usage-panel";
import { VerificationSection } from "@/components/verification-section";
import {
  ApiError,
  cancelTask,
  decideFinalReview,
  decideTaskPlan,
  getDashboardSummary,
  getFinalReview,
  getTask,
  getTaskDiff,
  getTaskInvestigation,
  getTaskPlan,
  getTaskPullRequest,
  getTaskStreamUrl,
  getTaskUsage,
  getTaskVerification,
  listTaskEvents,
  listTaskExecutions,
  refreshTaskPullRequest,
  retryTaskPullRequest,
  type AgentEvent,
  type ApiFinalReviewDecision,
  type ApiPlanDecision,
  type CodeEvidence,
  type EventEnvelope,
  type FinalReviewRead,
  type InvestigationReport,
  type PlanVersionRead,
  type PullRequestRead,
  type Task,
  type TaskDiffRead,
  type TaskPlanRead,
  type TaskStateStreamPayload,
  type TaskUsageResponse,
  type TaskVerificationRead,
  type ToolExecutionRead,
} from "@/lib/api";
import { useEventStream } from "@/lib/use-event-stream";
import {
  formatDurationMs,
  shouldFetchCodingArtifacts,
} from "@/lib/coding-helpers";
import { shouldFetchVerification } from "@/lib/verification-helpers";
import {
  canCancelTaskStatus,
  getPollIntervalMs,
  mapPlanDecisionError,
} from "@/lib/plan-helpers";

const REPORT_READY_STAGES = new Set<string>([
  "investigation_complete",
  "plan_validated",
  "await_plan_approval",
  "planning_approved",
  "coding_complete",
  "needs_clarification",
  "out_of_scope",
]);

function isPollingActive(task: Task): boolean {
  return getPollIntervalMs(task) !== null;
}

function safeHttpUrl(url: string | null | undefined): string | null {
  if (!url) {
    return null;
  }
  const trimmed = url.trim();
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return trimmed;
  }
  return null;
}

function readString(payload: Record<string, unknown>, key: string): string | null {
  const value = payload[key];
  return typeof value === "string" && value.length > 0 ? value : null;
}

function readNumber(payload: Record<string, unknown>, key: string): number | null {
  const value = payload[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function formatStageLabel(stage: string | null | undefined): string {
  if (!stage) {
    return "pending";
  }
  return stage.replaceAll("_", " ");
}

interface TimelineEntry {
  title: string;
  detail: string;
  tone: "default" | "rate_limit" | "error" | "success" | "cancelled";
}

function describeEvent(event: AgentEvent): TimelineEntry {
  const payload = event.payload ?? {};
  switch (event.event_type) {
    case "task_created":
      return {
        title: "Task created",
        detail: "Task record persisted in PostgreSQL.",
        tone: "default",
      };
    case "issue_ingested": {
      const issueNum = readNumber(payload, "issue_number");
      return {
        title: "Issue snapshot stored",
        detail:
          issueNum !== null
            ? `Stored untrusted snapshot for issue #${issueNum}.`
            : "Stored untrusted issue snapshot.",
        tone: "default",
      };
    }
    case "task_queued": {
      const celeryId = readString(payload, "celery_task_id");
      return {
        title: "Queued for worker",
        detail: celeryId ? `Job ID: ${celeryId}` : "Dispatched to agent worker.",
        tone: "default",
      };
    }
    case "node_transition": {
      const fromStage = readString(payload, "from_stage");
      const toStage = readString(payload, "to_stage");
      const node = readString(payload, "node");
      const statusText = readString(payload, "status");
      const transition =
        fromStage && toStage
          ? `${formatStageLabel(fromStage)} -> ${formatStageLabel(toStage)}`
          : formatStageLabel(toStage ?? node ?? "stage");
      return {
        title: `Stage: ${formatStageLabel(toStage ?? node ?? "transition")}`,
        detail: statusText ? `${transition} (${statusText})` : transition,
        tone:
          toStage === "investigation_complete" || toStage === "coding_complete"
            ? "success"
            : toStage === "needs_clarification"
              ? "rate_limit"
              : "default",
      };
    }
    case "llm_rate_limit_wait": {
      const limitKind = readString(payload, "limit_kind");
      const waitSeconds = readNumber(payload, "wait_seconds");
      const model = readString(payload, "model");
      const node = readString(payload, "node");
      const parts = [
        node ? `node ${formatStageLabel(node)}` : null,
        model ? `model ${model}` : null,
        limitKind ? `limit ${limitKind}` : null,
        waitSeconds !== null ? `wait ${waitSeconds.toFixed(1)}s` : null,
      ].filter((part): part is string => part !== null);
      return {
        title: "Waiting for rate limit",
        detail:
          parts.length > 0
            ? parts.join(" · ")
            : "LLM router paused until provider quota window resets.",
        tone: "rate_limit",
      };
    }
    case "llm_call": {
      const node = readString(payload, "node");
      const model = readString(payload, "model");
      const totalTokens = readNumber(payload, "total_tokens");
      const latencyMs = readNumber(payload, "latency_ms");
      const outcome = readString(payload, "outcome");
      const parts = [
        model ?? null,
        totalTokens !== null ? `${totalTokens} tokens` : null,
        latencyMs !== null ? `${Math.round(latencyMs)}ms` : null,
        outcome ?? null,
      ].filter((part): part is string => part !== null);
      return {
        title: node ? `LLM call (${formatStageLabel(node)})` : "LLM call",
        detail: parts.length > 0 ? parts.join(" · ") : "Completed model call.",
        tone: "default",
      };
    }
    case "cancellation_requested":
      return {
        title: "Cancellation requested",
        detail: "Stop signal sent to worker.",
        tone: "cancelled",
      };
    case "task_cancelled":
      return {
        title: "Task cancelled",
        detail: "Worker exited and cleaned up workspace.",
        tone: "cancelled",
      };
    case "run_failed": {
      const reason =
        readString(payload, "failure_reason") ??
        readString(payload, "error_type") ??
        "Worker execution failed.";
      return {
        title: "Run failed",
        detail: reason,
        tone: "error",
      };
    }
    case "plan_generated": {
      const version = readNumber(payload, "plan_version");
      const isRepair = payload["is_repair"] === true;
      return {
        title: isRepair ? "Plan repaired" : "Plan generated",
        detail: version !== null ? `Generated plan v${version}.` : "Generated plan.",
        tone: "default",
      };
    }
    case "plan_validated": {
      const valid = payload["valid"] === true;
      const version = readNumber(payload, "plan_version");
      return {
        title: valid ? "Plan validated" : "Plan validation failed",
        detail:
          version !== null
            ? `Plan v${version} ${valid ? "passed" : "failed"} deterministic checks.`
            : "Completed deterministic plan validation.",
        tone: valid ? "success" : "error",
      };
    }
    case "approval_requested": {
      const version = readNumber(payload, "plan_version");
      return {
        title: "Plan approval requested",
        detail:
          version !== null
            ? `Waiting for human decision on plan v${version}.`
            : "Waiting for human approval.",
        tone: "rate_limit",
      };
    }
    case "plan_decision_recorded": {
      const decision = readString(payload, "decision");
      return {
        title: "Plan decision recorded",
        detail: decision ? `Decision: ${formatStageLabel(decision)}.` : "Recorded decision.",
        tone: "default",
      };
    }
    case "plan_approved":
      return {
        title: "Plan approved",
        detail: "Plan approved. Coding starts in a later phase.",
        tone: "success",
      };
    case "plan_rejected":
      return {
        title: "Plan rejected",
        detail: readString(payload, "comment") ?? "Plan rejected by reviewer.",
        tone: "cancelled",
      };
    case "plan_revision_requested":
      return {
        title: "Plan revision requested",
        detail: readString(payload, "comment") ?? "Generating revised plan.",
        tone: "rate_limit",
      };
    case "approval_expired":
      return {
        title: "Plan approval expired",
        detail: "Approval window timed out without action.",
        tone: "error",
      };
    case "plan_approval_verified": {
      const version = readNumber(payload, "plan_version");
      return {
        title: "Plan approval verified",
        detail:
          version !== null
            ? `Verified approved plan v${version} before creating sandbox.`
            : "Verified approved implementation plan.",
        tone: "success",
      };
    }
    case "sandbox_created": {
      const branch = readString(payload, "branch_name");
      const sha = readString(payload, "base_commit");
      return {
        title: "Sandbox created",
        detail:
          branch && sha
            ? `Branch ${branch} at ${sha.slice(0, 12)}`
            : "Isolated container started with network disabled.",
        tone: "default",
      };
    }
    case "edits_generated": {
      const editCount = readNumber(payload, "edit_count");
      return {
        title: "Edits generated",
        detail:
          editCount !== null
            ? `Generated ${editCount} structured file edit${editCount === 1 ? "" : "s"}.`
            : "Generated structured file edits.",
        tone: "default",
      };
    }
    case "edits_applied": {
      const modified = Array.isArray(payload["modified_files"])
        ? payload["modified_files"].length
        : 0;
      const created = Array.isArray(payload["created_files"])
        ? payload["created_files"].length
        : 0;
      return {
        title: "Edits applied in sandbox",
        detail: `Modified ${modified} file(s), created ${created} file(s).`,
        tone: "success",
      };
    }
    case "diff_inspected": {
      const filesChanged = readNumber(payload, "files_changed");
      const insertions = readNumber(payload, "insertions");
      const deletions = readNumber(payload, "deletions");
      return {
        title: "Diff inspected",
        detail:
          filesChanged !== null && insertions !== null && deletions !== null
            ? `${filesChanged} file(s) changed (+${insertions} / -${deletions}); secret scan passed.`
            : "Verified diff scope and secret scan.",
        tone: "success",
      };
    }
    case "static_checks_completed": {
      const passed = payload["passed"] === true;
      const count = readNumber(payload, "checks_run");
      return {
        title: passed ? "Static checks passed" : "Static checks reported issues",
        detail:
          count !== null
            ? `Ran ${count} allowlisted check command${count === 1 ? "" : "s"}.`
            : "Completed static checks.",
        tone: passed ? "success" : "rate_limit",
      };
    }
    case "coding_completed":
      return {
        title: "Coding completed",
        detail: "Code changes ready. Testing comes in a later phase.",
        tone: "success",
      };
    case "sandbox_destroyed":
      return {
        title: "Sandbox destroyed",
        detail: "Removed disposable container and workspace volume.",
        tone: "default",
      };
    case "sandbox_rematerialized":
      return {
        title: "Sandbox rematerialized",
        detail: "Recreated workspace from base commit and re-applied stored edits.",
        tone: "default",
      };
    case "test_setup_detected":
      return {
        title: "Test setup detected",
        detail: `Framework: ${readString(payload, "framework") ?? "pytest"}.`,
        tone: "default",
      };
    case "dependencies_not_installed":
      return {
        title: "Dependencies not installed",
        detail: "Third-party dependency installation is disabled (SANDBOX_DEPENDENCY_INSTALL_ENABLED=false).",
        tone: "rate_limit",
      };
    case "tests_selected":
      return {
        title: "Tests selected",
        detail: "Selected relevant test targets from plan and changed files.",
        tone: "default",
      };
    case "test_run_completed": {
      const phase = readString(payload, "phase") ?? "test";
      const cls = readString(payload, "classification") ?? "completed";
      return {
        title: `Test run (${phase}): ${formatStageLabel(cls)}`,
        detail: `Exit code ${readNumber(payload, "exit_code") ?? "?"}`,
        tone: cls === "passed" ? "success" : "rate_limit",
      };
    }
    case "broad_tests_skipped":
      return {
        title: "Broad test suite skipped",
        detail: readString(payload, "reason") ?? "Skipped broad suite.",
        tone: "default",
      };
    case "tests_aggregated":
      return {
        title: "Test results aggregated",
        detail: `Relevant: ${formatStageLabel(readString(payload, "relevant_classification"))}.`,
        tone: "default",
      };
    case "repair_attempt_started":
      return {
        title: `Repair attempt #${readNumber(payload, "attempt") ?? "?"} started`,
        detail: `Failing tests before: ${readNumber(payload, "failures_before") ?? 0}.`,
        tone: "rate_limit",
      };
    case "repair_attempt_finished":
      return {
        title: `Repair attempt #${readNumber(payload, "attempt") ?? "?"}: ${readString(payload, "result") ?? "done"}`,
        detail: `Tokens used: ${readNumber(payload, "tokens_used") ?? 0}.`,
        tone: readString(payload, "result") === "applied" ? "success" : "rate_limit",
      };
    case "review_verified":
      return {
        title: "Diff review verified",
        detail: `Matches plan: ${payload["matches_plan"] === true ? "yes" : "no"}.`,
        tone: "default",
      };
    case "verification_completed": {
      const outcome = readString(payload, "outcome") ?? "needs_human_review";
      return {
        title:
          outcome === "ready_for_review"
            ? "Verification: Ready for human review"
            : "Verification: Needs human review",
        detail: `Repair attempts: ${readNumber(payload, "repair_attempts") ?? 0}.`,
        tone: outcome === "ready_for_review" ? "success" : "rate_limit",
      };
    }
    default: {
      const toolName = readString(payload, "tool_name") ?? readString(payload, "tool");
      if (toolName) {
        const statusVal = readString(payload, "status") ?? readString(payload, "outcome");
        return {
          title: `Tool: ${toolName}`,
          detail: statusVal ?? `Executed by ${event.agent}.`,
          tone: "default",
        };
      }
      return {
        title: formatStageLabel(event.event_type),
        detail: `Recorded by ${event.agent}.`,
        tone: "default",
      };
    }
  }
}

function EvidenceBlock({
  evidenceId,
  evidence,
}: {
  evidenceId: string;
  evidence: CodeEvidence | undefined;
}) {
  if (!evidence) {
    return (
      <div className="rounded border border-amber-500/40 bg-amber-950/30 p-3 text-xs text-amber-200">
        Referenced evidence <code className="font-mono">{evidenceId}</code> was not
        found in the report evidence list (unverified).
      </div>
    );
  }

  return (
    <div
      className={`rounded border p-3 ${
        evidence.verified
          ? "border-zinc-800 bg-zinc-900/70"
          : "border-amber-500/50 bg-amber-950/20"
      }`}
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-zinc-300">
            {evidence.id}
          </span>
          <code className="font-mono text-zinc-100">
            {evidence.path}:{evidence.start_line}-{evidence.end_line}
          </code>
        </div>
        {evidence.verified ? (
          <span className="rounded-full border border-emerald-500/40 bg-emerald-950/40 px-2 py-0.5 font-medium text-emerald-300">
            Verified
          </span>
        ) : (
          <span className="rounded-full border border-amber-500/60 bg-amber-950/60 px-2 py-0.5 font-medium text-amber-200">
            Unverified evidence — not confirmed verbatim on disk
          </span>
        )}
      </div>
      <pre className="overflow-x-auto rounded border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs whitespace-pre-wrap break-words text-zinc-200">
        <code>{evidence.snippet}</code>
      </pre>
    </div>
  );
}

function outcomeStyle(outcome: InvestigationReport["outcome"]): {
  label: string;
  classes: string;
} {
  switch (outcome) {
    case "investigated":
      return {
        label: "Investigated",
        classes: "border-emerald-500/40 bg-emerald-950/40 text-emerald-300",
      };
    case "needs_clarification":
      return {
        label: "Needs clarification",
        classes: "border-amber-500/50 bg-amber-950/50 text-amber-200",
      };
    case "out_of_scope":
      return {
        label: "Out of scope",
        classes: "border-rose-500/40 bg-rose-950/40 text-rose-200",
      };
  }
}

export default function TaskDetailPage() {
  const params = useParams<{ id: string }>();
  const taskId = typeof params?.id === "string" ? params.id : "";

  if (!taskId) {
    return (
      <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 p-6 text-rose-200">
        <h1 className="text-base font-semibold">Unable to load task</h1>
        <p className="mt-1 text-sm">Invalid task ID</p>
        <Link
          href="/tasks"
          className="mt-4 inline-block rounded border border-zinc-700 px-3 py-1.5 text-sm font-medium text-zinc-300 hover:bg-zinc-900"
        >
          Back to tasks
        </Link>
      </div>
    );
  }

  return <TaskDetailContent key={taskId} taskId={taskId} />;
}

function TaskDetailContent({ taskId }: { taskId: string }) {
  const [task, setTask] = useState<Task | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [report, setReport] = useState<InvestigationReport | null>(null);

  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [initialMaxSeq, setInitialMaxSeq] = useState<number>(0);

  const [reportLoading, setReportLoading] = useState<boolean>(false);
  const [reportError, setReportError] = useState<string | null>(null);
  const [reportChecked, setReportChecked] = useState<boolean>(false);

  const [planData, setPlanData] = useState<TaskPlanRead | null>(null);
  const [planLoading, setPlanLoading] = useState<boolean>(false);
  const [planError, setPlanError] = useState<string | null>(null);
  const [planChecked, setPlanChecked] = useState<boolean>(false);
  const [submittingDecision, setSubmittingDecision] =
    useState<ApiPlanDecision | null>(null);
  const [decisionError, setDecisionError] = useState<string | null>(null);

  const [diffData, setDiffData] = useState<TaskDiffRead | null>(null);
  const [diffLoading, setDiffLoading] = useState<boolean>(false);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [diffChecked, setDiffChecked] = useState<boolean>(false);
  const [executions, setExecutions] = useState<ToolExecutionRead[]>([]);
  const [executionsLoading, setExecutionsLoading] = useState<boolean>(false);
  const [executionsError, setExecutionsError] = useState<string | null>(null);

  const [verificationData, setVerificationData] =
    useState<TaskVerificationRead | null>(null);
  const [verificationLoading, setVerificationLoading] = useState<boolean>(false);
  const [verificationError, setVerificationError] = useState<string | null>(
    null,
  );
  const [verificationChecked, setVerificationChecked] =
    useState<boolean>(false);

  const [finalReview, setFinalReview] = useState<FinalReviewRead | null>(null);
  const [finalReviewLoading, setFinalReviewLoading] = useState<boolean>(false);
  const [finalReviewError, setFinalReviewError] = useState<string | null>(null);
  const [submittingFinalDecision, setSubmittingFinalDecision] =
    useState<ApiFinalReviewDecision | null>(null);
  const [finalDecisionError, setFinalDecisionError] = useState<string | null>(
    null,
  );

  const [pullRequest, setPullRequest] = useState<PullRequestRead | null>(null);
  const [pullRequestLoading, setPullRequestLoading] = useState<boolean>(false);
  const [pullRequestError, setPullRequestError] = useState<string | null>(null);
  const [refreshingPr, setRefreshingPr] = useState<boolean>(false);
  const [retryingPr, setRetryingPr] = useState<boolean>(false);
  const [prActionError, setPrActionError] = useState<string | null>(null);

  const [isCancelling, setIsCancelling] = useState<boolean>(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [refreshNonce, setRefreshNonce] = useState<number>(0);

  const [activeTab, setActiveTab] = useState<TaskTabId>("overview");
  const [usage, setUsage] = useState<TaskUsageResponse | null>(null);
  const [repoName, setRepoName] = useState<string | null>(null);
  const [streamExpiresAt, setStreamExpiresAt] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const mountedRef = useRef<boolean>(true);
  const reportLoadedRef = useRef<boolean>(false);
  const hasLoadedTaskRef = useRef<boolean>(false);

  const fetchVerification = useCallback(async (id: string) => {
    setVerificationLoading(true);
    setVerificationError(null);
    try {
      const data = await getTaskVerification(id);
      if (!mountedRef.current) {
        return;
      }
      setVerificationData(data);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setVerificationData(null);
      } else {
        setVerificationError(
          err instanceof Error
            ? err.message
            : "Failed to load verification results",
        );
      }
    } finally {
      if (mountedRef.current) {
        setVerificationLoading(false);
        setVerificationChecked(true);
      }
    }
  }, []);

  const fetchPlan = useCallback(async (id: string) => {
    setPlanLoading(true);
    setPlanError(null);
    try {
      const data = await getTaskPlan(id);
      if (!mountedRef.current) {
        return;
      }
      setPlanData(data);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setPlanData(null);
      } else {
        setPlanError(
          err instanceof Error ? err.message : "Failed to load implementation plan",
        );
      }
    } finally {
      if (mountedRef.current) {
        setPlanLoading(false);
        setPlanChecked(true);
      }
    }
  }, []);

  const fetchCodingOutputs = useCallback(async (id: string) => {
    setDiffLoading(true);
    setExecutionsLoading(true);
    setDiffError(null);
    setExecutionsError(null);

    const [diffResult, execResult] = await Promise.allSettled([
      getTaskDiff(id),
      listTaskExecutions(id, 100, 0),
    ]);
    if (!mountedRef.current) {
      return;
    }

    if (diffResult.status === "fulfilled") {
      setDiffData(diffResult.value);
    } else if (diffResult.reason instanceof ApiError && diffResult.reason.status === 404) {
      setDiffData(null);
    } else {
      setDiffError(
        diffResult.reason instanceof Error
          ? diffResult.reason.message
          : "Failed to load code diff",
      );
    }
    setDiffLoading(false);
    setDiffChecked(true);

    if (execResult.status === "fulfilled") {
      setExecutions(execResult.value.items);
    } else {
      setExecutionsError(
        execResult.reason instanceof Error
          ? execResult.reason.message
          : "Failed to load execution logs",
      );
    }
    setExecutionsLoading(false);
  }, []);

  const fetchFinalReview = useCallback(async (id: string) => {
    setFinalReviewLoading(true);
    setFinalReviewError(null);
    try {
      const data = await getFinalReview(id);
      if (!mountedRef.current) {
        return;
      }
      setFinalReview(data);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setFinalReview(null);
      } else {
        setFinalReviewError(
          err instanceof Error ? err.message : "Failed to load final review",
        );
      }
    } finally {
      if (mountedRef.current) {
        setFinalReviewLoading(false);
      }
    }
  }, []);

  const fetchPullRequest = useCallback(async (id: string) => {
    setPullRequestLoading(true);
    setPullRequestError(null);
    try {
      const data = await getTaskPullRequest(id);
      if (!mountedRef.current) {
        return;
      }
      setPullRequest(data);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setPullRequest(null);
      } else {
        setPullRequestError(
          err instanceof Error
            ? err.message
            : "Failed to load pull request status",
        );
      }
    } finally {
      if (mountedRef.current) {
        setPullRequestLoading(false);
      }
    }
  }, []);

  const fetchInvestigation = useCallback(async (id: string) => {
    setReportLoading(true);
    setReportError(null);
    try {
      const data = await getTaskInvestigation(id);
      if (!mountedRef.current) {
        return;
      }
      reportLoadedRef.current = true;
      setReport(data);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setReport(null);
      } else {
        setReportError(
          err instanceof Error
            ? err.message
            : "Failed to load investigation report",
        );
      }
    } finally {
      if (mountedRef.current) {
        setReportLoading(false);
        setReportChecked(true);
      }
    }
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const syncFromHash = () => {
      setActiveTab(parseTaskTabHash(window.location.hash));
    };
    const timer = setTimeout(syncFromHash, 0);
    window.addEventListener("hashchange", syncFromHash);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("hashchange", syncFromHash);
    };
  }, []);

  const handleSelectTab = useCallback((tabId: TaskTabId) => {
    setActiveTab(tabId);
    if (typeof window !== "undefined") {
      window.history.replaceState(null, "", `#${tabId}`);
    }
  }, []);

  const loadTaskAndArtifacts = useCallback(
    async (isInitial: boolean) => {
      try {
        const [taskData, eventsData, usageData] = await Promise.all([
          getTask(taskId),
          listTaskEvents(taskId, 100, 0),
          getTaskUsage(taskId).catch(() => null),
        ]);
        if (!mountedRef.current) {
          return;
        }

        hasLoadedTaskRef.current = true;
        setPollError(null);
        setError(null);
        setTask(taskData);
        setEvents(eventsData.items);
        if (usageData) {
          setUsage(usageData);
        }
        if (isInitial) {
          void getDashboardSummary()
            .then((summary) => {
              if (!mountedRef.current) {
                return;
              }
              const repo = summary.repositories.find(
                (r) => r.id === taskData.repository_id,
              );
              if (repo) {
                setRepoName(`${repo.owner}/${repo.name}`);
              }
            })
            .catch(() => {});
        }
        const maxSeq = eventsData.items.reduce(
          (acc, ev) => (typeof ev.seq === "number" && ev.seq > acc ? ev.seq : acc),
          0,
        );
        setInitialMaxSeq((prev) => Math.max(prev, maxSeq));
        setLoading(false);

        const shouldFetchReport =
          !reportLoadedRef.current &&
          (isInitial ||
            (taskData.current_stage !== null &&
              REPORT_READY_STAGES.has(taskData.current_stage)) ||
            !isPollingActive(taskData));

        if (shouldFetchReport && taskData.status !== "CREATED") {
          void fetchInvestigation(taskId);
        }

        const shouldFetchPlan =
          taskData.status === "AWAITING_PLAN_APPROVAL" ||
          taskData.status === "PLANNING_APPROVED" ||
          taskData.current_stage === "await_plan_approval" ||
          taskData.current_stage === "planning_revision" ||
          taskData.current_stage === "planning_approved" ||
          taskData.failure_reason === "PLAN_INVALID" ||
          taskData.failure_reason === "PLAN_REJECTED" ||
          taskData.failure_reason === "APPROVAL_EXPIRED";

        if (shouldFetchPlan) {
          void fetchPlan(taskId);
        }

        if (shouldFetchCodingArtifacts(taskData)) {
          void fetchCodingOutputs(taskId);
        }

        if (shouldFetchVerification(taskData)) {
          void fetchVerification(taskId);
        }

        if (taskData.status === "AWAITING_HUMAN_REVIEW") {
          void fetchFinalReview(taskId);
        }

        if (
          taskData.status === "CREATING_PR" ||
          taskData.status === "COMPLETED" ||
          taskData.status === "FAILED"
        ) {
          void fetchPullRequest(taskId);
        }
      } catch (err) {
        if (!mountedRef.current) {
          return;
        }
        const message =
          err instanceof Error ? err.message : "Failed to load task details";
        if (isInitial || !hasLoadedTaskRef.current) {
          setError(message);
          setLoading(false);
          return;
        }
        setPollError(message);
      }
    },
    [
      taskId,
      fetchInvestigation,
      fetchPlan,
      fetchCodingOutputs,
      fetchVerification,
      fetchFinalReview,
      fetchPullRequest,
    ],
  );

  useEffect(() => {
    mountedRef.current = true;
    const timer = setTimeout(() => {
      void loadTaskAndArtifacts(refreshNonce === 0);
    }, 0);
    return () => {
      clearTimeout(timer);
      mountedRef.current = false;
    };
  }, [loadTaskAndArtifacts, refreshNonce]);

  const isTerminalTask =
    task?.status === "COMPLETED" ||
    task?.status === "FAILED" ||
    task?.status === "CANCELLED";

  const stream = useEventStream({
    url: (() => {
      if (!task || isTerminalTask) {
        return null;
      }
      try {
        return getTaskStreamUrl(taskId, initialMaxSeq);
      } catch {
        return null;
      }
    })(),
    initialSeq: initialMaxSeq,
    onEnvelope: (env: EventEnvelope) => {
      setEvents((prev) => {
        if (prev.some((e) => e.id === env.id || e.seq === env.seq)) {
          return prev;
        }
        const next: AgentEvent = {
          id: env.id,
          task_id: env.task_id,
          run_id: env.run_id,
          seq: env.seq,
          agent: "worker",
          event_type: env.type,
          payload: env.data,
          created_at: env.ts,
        };
        return [...prev, next].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
      });
    },
    onTaskState: (state: TaskStateStreamPayload) => {
      setStreamExpiresAt(state.pending_approval_expires_at ?? null);
      void loadTaskAndArtifacts(false);
    },
    onEnd: () => {
      void loadTaskAndArtifacts(false);
    },
    onCatchUp: async (afterSeq) => {
      const res = await listTaskEvents(taskId, 100, 0, afterSeq);
      setEvents((prev) => {
        const seen = new Set(prev.map((e) => e.id));
        const added = res.items.filter((e) => !seen.has(e.id));
        return added.length > 0 ? [...prev, ...added] : prev;
      });
      await loadTaskAndArtifacts(false);
    },
    onPoll: async () => {
      await loadTaskAndArtifacts(false);
    },
  });

  async function handleFinalReviewDecision(
    decision: ApiFinalReviewDecision,
    review: FinalReviewRead,
    comment: string | null,
  ) {
    if (!task || submittingFinalDecision !== null) {
      return;
    }
    setSubmittingFinalDecision(decision);
    setFinalDecisionError(null);
    try {
      await decideFinalReview(task.id, {
        decision,
        diff_hash: review.diff_hash,
        verification_hash: review.verification_hash,
        base_sha: review.base_sha,
        comment,
      });
      if (!mountedRef.current) {
        return;
      }
      handleManualRefresh();
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      setFinalDecisionError(
        err instanceof Error ? err.message : "Failed to submit final review decision",
      );
    } finally {
      if (mountedRef.current) {
        setSubmittingFinalDecision(null);
      }
    }
  }

  async function handleRefreshPullRequest() {
    if (!task || refreshingPr) {
      return;
    }
    setRefreshingPr(true);
    setPrActionError(null);
    try {
      const updated = await refreshTaskPullRequest(task.id);
      if (!mountedRef.current) {
        return;
      }
      setPullRequest(updated);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      setPrActionError(
        err instanceof Error ? err.message : "Failed to refresh pull request",
      );
    } finally {
      if (mountedRef.current) {
        setRefreshingPr(false);
      }
    }
  }

  async function handleRetryPullRequest() {
    if (!task || retryingPr) {
      return;
    }
    setRetryingPr(true);
    setPrActionError(null);
    try {
      const res = await retryTaskPullRequest(task.id);
      if (!mountedRef.current) {
        return;
      }
      if (res.pull_request) {
        setPullRequest(res.pull_request);
      }
      handleManualRefresh();
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      setPrActionError(
        err instanceof Error ? err.message : "Failed to retry pull request publish",
      );
    } finally {
      if (mountedRef.current) {
        setRetryingPr(false);
      }
    }
  }

  async function handleCancel() {
    if (!task || isCancelling) {
      return;
    }
    setIsCancelling(true);
    setCancelError(null);
    try {
      const updated = await cancelTask(task.id);
      if (!mountedRef.current) {
        return;
      }
      setTask((prev) => ({
        ...updated,
        run_summary: updated.run_summary ?? prev?.run_summary ?? null,
      }));
      const eventsData = await listTaskEvents(task.id, 100, 0);
      if (mountedRef.current) {
        setEvents(eventsData.items);
      }
    } catch (err) {
      if (mountedRef.current) {
        setCancelError(
          err instanceof Error ? err.message : "Failed to cancel task",
        );
      }
    } finally {
      if (mountedRef.current) {
        setIsCancelling(false);
      }
    }
  }

  function handleManualRefresh() {
    setRefreshNonce((prev) => prev + 1);
    if (!reportLoadedRef.current) {
      void fetchInvestigation(taskId);
    }
    void fetchPlan(taskId);
    if (task && shouldFetchCodingArtifacts(task)) {
      void fetchCodingOutputs(taskId);
    }
  }

  async function handlePlanDecision(
    decision: ApiPlanDecision,
    viewedVersion: PlanVersionRead,
    comment: string | null,
  ) {
    if (!task || submittingDecision !== null) {
      return;
    }
    setSubmittingDecision(decision);
    setDecisionError(null);
    try {
      await decideTaskPlan(task.id, {
        decision,
        plan_version: viewedVersion.version,
        plan_hash: viewedVersion.content_hash,
        comment,
      });
      if (!mountedRef.current) {
        return;
      }
      setRefreshNonce((prev) => prev + 1);
      await Promise.all([fetchPlan(task.id), getTask(task.id).then(setTask)]);
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      const mapped = mapPlanDecisionError(err);
      setDecisionError(mapped.message);
      if (mapped.shouldRefresh) {
        setRefreshNonce((prev) => prev + 1);
        void fetchPlan(task.id);
      }
    } finally {
      if (mountedRef.current) {
        setSubmittingDecision(null);
      }
    }
  }

  const evidenceById = useMemo(() => {
    const map = new Map<string, CodeEvidence>();
    if (report) {
      for (const item of report.evidence) {
        map.set(item.id, item);
      }
    }
    return map;
  }, [report]);

  const unreferencedEvidence = useMemo(() => {
    if (!report) {
      return [];
    }
    const cited = new Set<string>();
    for (const fact of report.facts) {
      for (const id of fact.evidence_ids) {
        cited.add(id);
      }
    }
    for (const hyp of report.hypotheses) {
      for (const id of hyp.evidence_ids) {
        cited.add(id);
      }
    }
    return report.evidence.filter((item) => !cited.has(item.id));
  }, [report]);

  const unverifiedCount = useMemo(() => {
    if (!report) {
      return 0;
    }
    return report.evidence.filter((item) => !item.verified).length;
  }, [report]);

  const waitingForRateLimit = useMemo(() => {
    if (!task || !isPollingActive(task) || events.length === 0) {
      return false;
    }
    const latest = events[events.length - 1];
    return latest?.event_type === "llm_rate_limit_wait";
  }, [task, events]);

  const isTerminalForClock =
    task?.status === "COMPLETED" ||
    task?.status === "FAILED" ||
    task?.status === "CANCELLED";

  useEffect(() => {
    if (!task || isTerminalForClock) {
      return;
    }
    const timer = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, [task, isTerminalForClock]);

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="h-28 animate-pulse rounded-lg border border-zinc-800 bg-zinc-900/60 p-6" />
        <div className="h-48 animate-pulse rounded-lg border border-zinc-800 bg-zinc-900/60 p-6" />
      </div>
    );
  }

  if (error || !task) {
    return (
      <div className="space-y-4">
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 p-6 text-rose-200">
          <h1 className="text-base font-semibold">Unable to load task</h1>
          <p className="mt-1 text-sm">{error ?? "Task not found"}</p>
          <div className="mt-4 flex gap-3">
            <button
              type="button"
              onClick={() => {
                setLoading(true);
                setError(null);
                handleManualRefresh();
              }}
              className="rounded border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-sm font-medium text-zinc-100 hover:bg-zinc-800"
            >
              Retry
            </button>
            <Link
              href="/tasks"
              className="rounded border border-zinc-700 px-3 py-1.5 text-sm font-medium text-zinc-300 hover:bg-zinc-900"
            >
              Back to tasks
            </Link>
          </div>
        </div>
      </div>
    );
  }

  const issueHref = safeHttpUrl(task.issue_url);
  const runSummary = task.run_summary ?? { llm_calls: 0, tokens: 0, model: null };
  const polling = isPollingActive(task);

  const createdMs = new Date(task.created_at).getTime();
  const endMs = isTerminalForClock
    ? new Date(task.updated_at).getTime()
    : nowMs;
  const elapsedSeconds = Math.max(0, Math.floor((endMs - createdMs) / 1000));
  const elapsedHours = Math.floor(elapsedSeconds / 3600);
  const elapsedMinutes = Math.floor((elapsedSeconds % 3600) / 60);
  const elapsedRemSeconds = elapsedSeconds % 60;
  const elapsedText =
    elapsedHours > 0
      ? `${elapsedHours}h ${elapsedMinutes}m`
      : elapsedMinutes > 0
        ? `${elapsedMinutes}m ${elapsedRemSeconds}s`
        : `${elapsedRemSeconds}s`;

  const totalTokensDisplay = usage?.total_tokens ?? runSummary.tokens;
  const estCostDisplay =
    usage?.estimated_cost_usd !== null && usage?.estimated_cost_usd !== undefined
      ? `$${usage.estimated_cost_usd.toFixed(4)} (est.)`
      : "Not configured";

  const actionExpiresAt =
    streamExpiresAt ??
    planData?.latest?.approval?.expires_at ??
    finalReview?.expires_at ??
    null;

  const tabs: TaskTabDefinition[] = [
    { id: "overview", label: "Overview" },
    { id: "timeline", label: "Timeline", badge: events.length },
    { id: "evidence", label: "Evidence" },
    { id: "plan", label: "Plan" },
    {
      id: "changes",
      label: "Changes",
      badge: task.coding_summary?.files_changed ?? null,
    },
    { id: "tests-review", label: "Tests & Review" },
    { id: "pull-request", label: "Pull request" },
    { id: "logs", label: "Logs", badge: executions.length },
    { id: "report", label: "Report" },
  ];

  return (
    <div className="space-y-6">
      <div className="sr-only" aria-live="polite">
        Task status: {task.status}, stage: {formatStageLabel(task.current_stage)}
      </div>

      {/* Sticky Header */}
      <header className="sticky top-0 z-20 rounded-lg border border-zinc-800 bg-zinc-950/95 p-4 backdrop-blur">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <Link
                href="/tasks"
                className="font-medium text-zinc-400 hover:text-zinc-100"
              >
                &larr; Tasks
              </Link>
              <span className="text-zinc-600">/</span>
              <span className="font-mono text-zinc-300">
                {repoName ?? task.repository_id}
              </span>
              <span className="font-mono text-zinc-400">
                #{task.issue_number}
              </span>
              <StatusBadge status={task.status} />
              <span className="rounded-full border border-zinc-700 bg-zinc-800 px-2.5 py-0.5 font-medium text-zinc-200">
                Stage: {formatStageLabel(task.current_stage)}
              </span>
              {waitingForRateLimit && (
                <span className="rounded-full border border-amber-500/50 bg-amber-950/50 px-2.5 py-0.5 font-medium text-amber-200">
                  Waiting for rate limit
                </span>
              )}
            </div>
            <h1 className="truncate text-lg font-semibold text-zinc-100">
              {task.issue_title ?? `Issue #${task.issue_number}`}
            </h1>
          </div>

          <div className="flex flex-wrap items-center gap-3 text-xs">
            <div className="flex flex-wrap items-center gap-3 rounded border border-zinc-800 bg-zinc-900/70 px-3 py-1.5">
              <span>
                <span className="text-zinc-400">Elapsed: </span>
                <span className="font-mono font-semibold text-zinc-100">
                  {elapsedText}
                </span>
              </span>
              <span>
                <span className="text-zinc-400">Tokens: </span>
                <span className="font-mono font-semibold text-zinc-100">
                  {totalTokensDisplay.toLocaleString()}
                </span>
              </span>
              <span>
                <span className="text-zinc-400">Cost (est.): </span>
                <span className="font-mono font-semibold text-zinc-100">
                  {estCostDisplay}
                </span>
              </span>
            </div>

            <LiveStatusPill mode={stream.mode} />

            <button
              type="button"
              onClick={handleManualRefresh}
              className="rounded border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs font-medium text-zinc-200 hover:bg-zinc-800"
            >
              Refresh
            </button>

            {canCancelTaskStatus(task.status) && (
              <button
                type="button"
                onClick={() => void handleCancel()}
                disabled={isCancelling}
                className="rounded border border-rose-500/50 bg-rose-950/40 px-2.5 py-1.5 text-xs font-medium text-rose-200 hover:bg-rose-900/50 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {isCancelling ? "Cancelling..." : "Cancel"}
              </button>
            )}
          </div>
        </div>
      </header>

      <ActionNeededBanner
        task={task}
        expiresAt={actionExpiresAt}
        onJumpToTab={(tab: ActionBannerTargetTab) => handleSelectTab(tab)}
      />

      {pollError && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-950/30 px-4 py-3 text-sm text-amber-200">
          Live refresh error: {pollError}
        </div>
      )}

      {cancelError && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 px-4 py-3 text-sm text-rose-200">
          Cancel failed: {cancelError}
        </div>
      )}

      <TaskTabs tabs={tabs} activeTab={activeTab} onSelectTab={handleSelectTab} />

      {/* Tab: Overview */}
      <div
        role="tabpanel"
        id="tabpanel-overview"
        aria-labelledby="tab-overview"
        hidden={activeTab !== "overview"}
        className="space-y-6"
      >
        <TaskFailurePanel
          task={task}
          events={events}
          executions={executions}
        />

        <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="space-y-1">
              <h2 className="text-base font-semibold text-zinc-100">
                Task Summary
              </h2>
              {issueHref ? (
                <a
                  href={issueHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-block text-xs text-sky-400 hover:underline"
                >
                  {issueHref}
                </a>
              ) : task.issue_url ? (
                <p className="text-xs text-zinc-400">{task.issue_url}</p>
              ) : null}
            </div>

            <div className="grid grid-cols-2 gap-3 rounded-lg border border-zinc-800 bg-zinc-950/70 p-3 text-xs sm:grid-cols-3">
              <div>
                <div className="text-zinc-400">LLM calls</div>
                <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-100">
                  {runSummary.llm_calls}
                </div>
              </div>
              <div>
                <div className="text-zinc-400">Tokens</div>
                <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-100">
                  {runSummary.tokens.toLocaleString()}
                </div>
              </div>
              <div>
                <div className="text-zinc-400">Model</div>
                <div className="mt-0.5 max-w-[160px] truncate font-mono text-xs font-medium text-zinc-200">
                  {runSummary.model ?? "—"}
                </div>
              </div>
              {task.coding_summary && (
                <>
                  <div>
                    <div className="text-zinc-400">Files changed</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-100">
                      {task.coding_summary.files_changed}{" "}
                      <span className="text-xs font-normal text-emerald-300">
                        +{task.coding_summary.lines_added}
                      </span>{" "}
                      <span className="text-xs font-normal text-rose-300">
                        -{task.coding_summary.lines_removed}
                      </span>
                    </div>
                  </div>
                  <div>
                    <div className="text-zinc-400">Static checks</div>
                    <div className="mt-0.5 font-mono text-xs font-semibold text-zinc-100">
                      {task.coding_summary.static_checks_passed === true
                        ? "Passed"
                        : task.coding_summary.static_checks_passed === false
                          ? "Issues"
                          : "—"}
                    </div>
                  </div>
                  <div>
                    <div className="text-zinc-400">Sandbox time</div>
                    <div className="mt-0.5 font-mono text-xs font-semibold text-zinc-100">
                      {formatDurationMs(task.coding_summary.sandbox_duration_ms)}
                    </div>
                  </div>
                </>
              )}
            </div>
          </div>

          {task.failure_reason && (
            <div className="mt-4">
              <FailureExplanation code={task.failure_reason} />
            </div>
          )}
        </section>

        <TaskUsagePanel usage={usage} />
      </div>

      {/* Tab: Timeline */}
      <div
        role="tabpanel"
        id="tabpanel-timeline"
        aria-labelledby="tab-timeline"
        hidden={activeTab !== "timeline"}
      >
        <TaskTimeline
          events={events}
          executions={executions}
          stageDurations={usage?.stage_durations}
        />
      </div>

      {/* Tab: Pull request */}
      <div
        role="tabpanel"
        id="tabpanel-pull-request"
        aria-labelledby="tab-pull-request"
        hidden={activeTab !== "pull-request"}
      >
        <FinalReviewSection
          task={task}
          finalReview={finalReview}
          finalReviewLoading={finalReviewLoading}
          finalReviewError={finalReviewError}
          pullRequest={pullRequest}
          pullRequestLoading={pullRequestLoading}
          pullRequestError={pullRequestError}
          submittingDecision={submittingFinalDecision}
          decisionError={finalDecisionError}
          refreshingPr={refreshingPr}
          retryingPr={retryingPr}
          prActionError={prActionError}
          onRetryLoadFinalReview={() => void fetchFinalReview(task.id)}
          onSubmitDecision={handleFinalReviewDecision}
          onRefreshPullRequest={handleRefreshPullRequest}
          onRetryPullRequest={handleRetryPullRequest}
        />
      </div>

      {/* Tab: Plan */}
      <div
        role="tabpanel"
        id="tabpanel-plan"
        aria-labelledby="tab-plan"
        hidden={activeTab !== "plan"}
      >
        <PlanReviewSection
          task={task}
          planData={planData}
          planLoading={planLoading}
          planError={planError}
          planChecked={planChecked}
          submittingAction={submittingDecision}
          decisionError={decisionError}
          onRetryLoad={() => void fetchPlan(task.id)}
          onSubmitDecision={handlePlanDecision}
        />
      </div>

      {/* Tab: Tests & Review */}
      <div
        role="tabpanel"
        id="tabpanel-tests-review"
        aria-labelledby="tab-tests-review"
        hidden={activeTab !== "tests-review"}
      >
        <VerificationSection
          task={task}
          data={verificationData}
          loading={verificationLoading}
          error={verificationError}
          checked={verificationChecked}
          onRetry={() => void fetchVerification(task.id)}
        />
      </div>

      {/* Tab: Changes */}
      <div
        role="tabpanel"
        id="tabpanel-changes"
        aria-labelledby="tab-changes"
        hidden={activeTab !== "changes"}
        className="overflow-x-auto"
      >
        <CodingReviewSection
          task={task}
          diffData={diffData}
          diffLoading={diffLoading}
          diffError={diffError}
          diffChecked={diffChecked}
          executions={executions}
          executionsLoading={executionsLoading}
          executionsError={executionsError}
          onRetry={() => void fetchCodingOutputs(task.id)}
        />
      </div>

      {/* Tab: Evidence */}
      <div
        role="tabpanel"
        id="tabpanel-evidence"
        aria-labelledby="tab-evidence"
        hidden={activeTab !== "evidence"}
      >
        <section
          id="investigation-report"
          className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6"
        >
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-lg font-semibold text-zinc-100">
              Investigation Report
            </h2>
            {report && (
              <span
                className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${outcomeStyle(report.outcome).classes}`}
              >
                {outcomeStyle(report.outcome).label}
              </span>
            )}
          </div>

          {reportLoading && !report ? (
            <div className="rounded border border-zinc-800 bg-zinc-950/60 p-6 text-sm text-zinc-400">
              Loading investigation report...
            </div>
          ) : reportError ? (
            <div className="rounded border border-rose-500/40 bg-rose-950/30 p-4 text-sm text-rose-200">
              <p>{reportError}</p>
              <button
                type="button"
                onClick={() => void fetchInvestigation(task.id)}
                className="mt-3 rounded border border-zinc-700 bg-zinc-900 px-3 py-1 text-xs font-medium text-zinc-100 hover:bg-zinc-800"
              >
                Retry report load
              </button>
            </div>
          ) : !report ? (
            <div className="rounded border border-zinc-800 bg-zinc-950/60 p-6 text-sm text-zinc-400">
              {polling || task.status === "CREATED"
                ? "Investigation is in progress. The report will appear automatically once analysis finishes."
                : reportChecked
                  ? "No investigation report is available for this task."
                  : "Waiting for investigation report..."}
            </div>
          ) : (
            <div className="space-y-6">
              {report.outcome === "needs_clarification" && (
                <div className="rounded-lg border-2 border-amber-500/60 bg-amber-950/40 p-5">
                  <h3 className="text-base font-semibold text-amber-200">
                    Clarification Required Before Implementation
                  </h3>
                  <p className="mt-1 text-xs text-amber-100/80">
                    The investigation stopped cleanly because key details are missing
                    from the issue. Answer these questions before proceeding:
                  </p>
                  {report.missing_information.length > 0 ? (
                    <ol className="mt-3 list-decimal space-y-1.5 pl-5 text-sm font-medium text-amber-100">
                      {report.missing_information.map((question, idx) => (
                        <li key={idx}>{question}</li>
                      ))}
                    </ol>
                  ) : (
                    <p className="mt-3 text-sm text-amber-100">
                      No specific questions listed; see recommended next step below.
                    </p>
                  )}
                </div>
              )}

              {report.outcome === "out_of_scope" && (
                <div className="rounded-lg border border-rose-500/50 bg-rose-950/30 p-4 text-sm text-rose-200">
                  <span className="font-semibold">Out of scope: </span>
                  This issue falls outside the supported MVP scope.
                </div>
              )}

              <div>
                <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                  Summary
                </h3>
                <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-zinc-200">
                  {report.issue_summary}
                </p>
              </div>

              <div className="grid gap-4 sm:grid-cols-2">
                <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4">
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                    Expected Behavior
                  </h3>
                  <p className="mt-2 whitespace-pre-wrap text-sm text-zinc-200">
                    {report.expected_behavior}
                  </p>
                </div>
                <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4">
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                    Observed Behavior
                  </h3>
                  <p className="mt-2 whitespace-pre-wrap text-sm text-zinc-200">
                    {report.observed_behavior}
                  </p>
                </div>
              </div>

              <div>
                <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                  Relevant Files ({report.relevant_files.length})
                </h3>
                {report.relevant_files.length === 0 ? (
                  <p className="mt-2 text-sm text-zinc-400">
                    No relevant files identified.
                  </p>
                ) : (
                  <ul className="mt-2 space-y-2">
                    {report.relevant_files.map((file, idx) => (
                      <li
                        key={`${file.path}-${idx}`}
                        className="rounded border border-zinc-800 bg-zinc-950/60 p-3 text-sm"
                      >
                        <code className="font-mono text-xs text-sky-300">
                          {file.path}
                        </code>
                        <p className="mt-1 text-zinc-300">{file.reason}</p>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="rounded-lg border border-zinc-800 bg-zinc-950/40 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold uppercase tracking-wide text-emerald-300">
                    FACTS ({report.facts.length})
                  </h3>
                  {unverifiedCount > 0 && (
                    <span className="rounded border border-amber-500/50 bg-amber-950/40 px-2 py-0.5 text-xs text-amber-200">
                      {unverifiedCount} unverified evidence snippet
                      {unverifiedCount === 1 ? "" : "s"} in report
                    </span>
                  )}
                </div>
                <p className="mt-1 text-xs text-zinc-400">
                  Direct observations grounded in repository evidence.
                </p>
                {report.facts.length === 0 ? (
                  <p className="mt-3 text-sm text-zinc-400">
                    No facts recorded.
                  </p>
                ) : (
                  <div className="mt-3 space-y-4">
                    {report.facts.map((fact, idx) => (
                      <div
                        key={idx}
                        className="space-y-2 rounded border border-zinc-800 bg-zinc-900/50 p-4"
                      >
                        <p className="text-sm font-medium text-zinc-100">
                          {fact.statement}
                        </p>
                        {fact.evidence_ids.length === 0 ? (
                          <p className="text-xs text-amber-300">
                            No evidence linked (unverified claim).
                          </p>
                        ) : (
                          <div className="space-y-2">
                            {fact.evidence_ids.map((evId) => (
                              <EvidenceBlock
                                key={evId}
                                evidenceId={evId}
                                evidence={evidenceById.get(evId)}
                              />
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div className="rounded-lg border border-zinc-800 bg-zinc-950/40 p-4">
                <h3 className="text-sm font-semibold uppercase tracking-wide text-sky-300">
                  HYPOTHESES ({report.hypotheses.length})
                </h3>
                <p className="mt-1 text-xs text-zinc-400">
                  Inferred causes or next-step theories. Any confidence score is a{" "}
                  <strong className="text-zinc-200">model estimate only</strong> and
                  is not a calibrated probability.
                </p>
                {report.hypotheses.length === 0 ? (
                  <p className="mt-3 text-sm text-zinc-400">
                    No hypotheses recorded.
                  </p>
                ) : (
                  <div className="mt-3 space-y-4">
                    {report.hypotheses.map((hypothesis, idx) => (
                      <div
                        key={idx}
                        className="space-y-2 rounded border border-zinc-800 bg-zinc-900/50 p-4"
                      >
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <p className="text-sm font-medium text-zinc-100">
                            {hypothesis.description}
                          </p>
                          <span
                            className="rounded border border-zinc-700 bg-zinc-800 px-2 py-0.5 text-xs text-zinc-200"
                            title="Uncalibrated LLM estimate; not a calibrated probability"
                          >
                            Model estimate:{" "}
                            {Math.round(hypothesis.confidence * 100)}% (not a
                            calibrated probability)
                          </span>
                        </div>
                        {hypothesis.evidence_ids.length === 0 ? (
                          <p className="text-xs text-amber-300">
                            No evidence linked (unverified hypothesis).
                          </p>
                        ) : (
                          <div className="space-y-2">
                            {hypothesis.evidence_ids.map((evId) => (
                              <EvidenceBlock
                                key={evId}
                                evidenceId={evId}
                                evidence={evidenceById.get(evId)}
                              />
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {unreferencedEvidence.length > 0 && (
                <div>
                  <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                    Additional Recorded Evidence ({unreferencedEvidence.length})
                  </h3>
                  <div className="mt-2 space-y-2">
                    {unreferencedEvidence.map((item) => (
                      <EvidenceBlock
                        key={item.id}
                        evidenceId={item.id}
                        evidence={item}
                      />
                    ))}
                  </div>
                </div>
              )}

              {report.outcome !== "needs_clarification" && (
                <div>
                  <h3 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">
                    Missing Information
                  </h3>
                  {report.missing_information.length === 0 ? (
                    <p className="mt-2 text-sm text-zinc-400">None noted.</p>
                  ) : (
                    <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-zinc-200">
                      {report.missing_information.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              <div className="rounded border border-zinc-800 bg-zinc-950/60 p-4">
                <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
                  Recommended Next Step
                </h3>
                <p className="mt-2 whitespace-pre-wrap text-sm text-zinc-100">
                  {report.recommended_next_step}
                </p>
              </div>

              <div className="flex flex-wrap gap-4 border-t border-zinc-800 pt-3 text-xs text-zinc-400">
                <span>Model: {report.metadata.model}</span>
                <span>Prompt: {report.metadata.prompt_version}</span>
                <span>LLM calls: {report.metadata.llm_calls}</span>
                <span>Tokens: {report.metadata.tokens.toLocaleString()}</span>
                {report.metadata.commit_sha && (
                  <span>
                    Commit:{" "}
                    <code className="font-mono text-zinc-300">
                      {report.metadata.commit_sha.slice(0, 12)}
                    </code>
                  </span>
                )}
              </div>
            </div>
          )}
        </section>
      </div>

      {/* Tab: Logs */}
      <div
        role="tabpanel"
        id="tabpanel-logs"
        aria-labelledby="tab-logs"
        hidden={activeTab !== "logs"}
      >
        <TaskLogsPanel executions={executions} />
      </div>

      {/* Tab: Report */}
      <div
        role="tabpanel"
        id="tabpanel-report"
        aria-labelledby="tab-report"
        hidden={activeTab !== "report"}
        className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6 space-y-4"
      >
        <h2 className="text-lg font-semibold text-zinc-100">
          Consolidated Final Report
        </h2>
        <p className="text-sm text-zinc-400">
          View the full consolidated report combining investigation evidence, approved plan, diff, verification results, and pull request metadata.
        </p>
        <Link
          href={`/tasks/${encodeURIComponent(task.id)}/report`}
          className="inline-flex items-center rounded-md bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-500"
        >
          Open Full Report Page
        </Link>
      </div>
    </div>
  );
}
