export type TaskStatus =
  | "CREATED"
  | "QUEUED"
  | "ANALYZING"
  | "AWAITING_PLAN_APPROVAL"
  | "PLANNING_APPROVED"
  | "CODING"
  | "TESTING"
  | "REVIEWING"
  | "AWAITING_HUMAN_REVIEW"
  | "CREATING_PR"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED";

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
  next_cursor?: string | null;
}

export interface TaskRunSummary {
  llm_calls: number;
  tokens: number;
  model?: string | null;
}

export interface TaskCodingSummary {
  files_changed: number;
  lines_added: number;
  lines_removed: number;
  static_checks_passed: boolean | null;
  sandbox_duration_ms: number | null;
}

export type VerificationOutcome = "ready_for_review" | "needs_human_review";

export interface TaskVerificationSummary {
  outcome: VerificationOutcome | null;
  reasons: string[];
  repair_attempts_used: number;
  tests_passed: number;
  tests_failed: number;
  total_tokens: number;
}

export interface TestCounts {
  passed: number;
  failed: number;
  errors: number;
  skipped: number;
}

export interface TestFailure {
  test_id: string;
  file?: string | null;
  line?: number | null;
  message: string;
  excerpt: string;
  repo_frames: string[];
  origin?: "pre_existing" | "regression" | "new_test_failure" | null;
  flaky?: boolean;
}

export interface TestRunResult {
  phase: "baseline" | "relevant" | "broad" | "rerun";
  command: string;
  exit_code: number;
  duration_s: number;
  counts: TestCounts;
  failures: TestFailure[];
  classification: string;
  environment_failure_kind?: string | null;
  flaky: boolean;
  output_truncated: boolean;
  truncated_failures_count: number;
  reason?: string | null;
}

export interface RepairAttemptRecord {
  attempt: number;
  code_edits_artifact_id?: string | null;
  code_diff_artifact_id?: string | null;
  failures_before: number;
  failures_after: number;
  tokens_used: number;
  llm_calls: number;
  duration_s: number;
  result: string;
}

export interface ReviewRisk {
  description: string;
  severity: "low" | "medium" | "high";
  file?: string | null;
  line_range?: string | null;
  verified: boolean;
}

export interface UnrelatedChange {
  file: string;
  reason: string;
}

export interface TestCoverageAssessment {
  covers_reported_behavior: "yes" | "no" | "unclear";
  cited_tests: string[];
  reasoning: string;
}

export interface ReviewReport {
  matches_plan: boolean;
  unrelated_changes: UnrelatedChange[];
  correctness_risks: ReviewRisk[];
  security_risks: ReviewRisk[];
  test_coverage: TestCoverageAssessment;
  missing_evidence: string[];
  summary: string;
  review_incomplete: boolean;
}

export interface DeterministicPreChecks {
  files_outside_plan_scope: string[];
  new_dependencies_added: string[];
  ci_docker_manifest_changes: string[];
  source_without_test_changes: boolean;
  whitespace_only_churn_ratio: number;
  secret_hits: string[];
  files_changed: number;
  insertions: number;
  deletions: number;
}

export interface VerificationResult {
  outcome: VerificationOutcome;
  reasons: string[];
  test_runs: TestRunResult[];
  repair_attempts: RepairAttemptRecord[];
  review_report?: ReviewReport | null;
  pre_checks?: DeterministicPreChecks | null;
  base_sha: string;
  diff_hash?: string | null;
}

export interface TaskVerificationRead {
  artifact_id: string;
  run_id: string;
  created_at: string;
  verification: VerificationResult;
}

export interface CodeDiffFileStat {
  path: string;
  insertions: number;
  deletions: number;
  status: string;
}

export interface StaticCheckEntry {
  command: string;
  exit_code: number;
  stdout: string;
  stderr: string;
  duration_ms: number;
  timed_out: boolean;
  oom_killed: boolean;
  truncated: boolean;
}

export interface StaticCheckReport {
  passed: boolean;
  checks: StaticCheckEntry[];
  changed_python_files: string[];
  content_hash: string;
}

export interface TaskDiffRead {
  artifact_id: string;
  run_id: string;
  created_at: string;
  base_sha: string;
  branch_name: string;
  files_changed: number;
  lines_added: number;
  lines_removed: number;
  files: CodeDiffFileStat[];
  diff_text: string;
  truncated: boolean;
  content_hash: string;
  static_check_report: StaticCheckReport | null;
}

export interface ToolExecutionRead {
  id: string;
  run_id: string;
  tool_name: string;
  operation: string | null;
  command: string | null;
  target_paths: string[];
  status: string;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  output_truncated: boolean;
  duration_ms: number | null;
  resource_usage: Record<string, unknown> | null;
  error_code: string | null;
  created_at: string;
}

export interface Task {
  id: string;
  repository_id: string;
  issue_number: number;
  issue_title?: string | null;
  issue_url?: string | null;
  status: TaskStatus;
  current_stage: string | null;
  failure_reason: string | null;
  created_by: string;
  idempotency_key: string;
  created_at: string;
  updated_at: string;
  run_summary?: TaskRunSummary | null;
  coding_summary?: TaskCodingSummary | null;
  verification_summary?: TaskVerificationSummary | null;
}

export type InvestigationOutcome =
  | "investigated"
  | "needs_clarification"
  | "out_of_scope";

export interface RelevantFile {
  path: string;
  reason: string;
}

export interface CodeEvidence {
  id: string;
  path: string;
  start_line: number;
  end_line: number;
  snippet: string;
  verified: boolean;
}

export interface InvestigationFact {
  statement: string;
  evidence_ids: string[];
}

export interface InvestigationHypothesis {
  description: string;
  evidence_ids: string[];
  confidence: number;
}

export interface InvestigationRunMetadata {
  llm_calls: number;
  tokens: number;
  model: string;
  prompt_version: string;
  commit_sha?: string | null;
}

export interface InvestigationReport {
  outcome: InvestigationOutcome;
  issue_summary: string;
  expected_behavior: string;
  observed_behavior: string;
  relevant_files: RelevantFile[];
  evidence: CodeEvidence[];
  facts: InvestigationFact[];
  hypotheses: InvestigationHypothesis[];
  missing_information: string[];
  recommended_next_step: string;
  metadata: InvestigationRunMetadata;
}

export type PlanStepType = "inspect" | "modify" | "create" | "test";
export type PlanFileChangeType = "modify" | "create";
export type PlanTestAction = "add" | "update";
export type ApiPlanDecision = "approve" | "reject" | "revise";
export type StoredPlanDecision = "approved" | "rejected" | "revision_requested";

export interface PlanStep {
  id: string;
  type: PlanStepType;
  description: string;
  files: string[];
}

export interface PlanFileChange {
  path: string;
  change: PlanFileChangeType;
  reason: string;
}

export interface PlanTest {
  path: string;
  action: PlanTestAction;
  description: string;
}

export interface PlanRisk {
  description: string;
  mitigation: string;
}

export interface ImplementationPlan {
  objective: string;
  summary: string;
  steps: PlanStep[];
  files_to_change: PlanFileChange[];
  tests: PlanTest[];
  test_commands: string[];
  risks: PlanRisk[];
  assumptions: string[];
}

export interface PlanValidationResult {
  valid: boolean;
  blocking_errors: string[];
  warnings: string[];
  repair_attempts: number;
}

export interface PlanApprovalSummary {
  approval_id: string | null;
  status: string | null;
  decision: StoredPlanDecision | null;
  comment: string | null;
  decided_by: string | null;
  decided_at: string | null;
  expires_at: string | null;
  applied_at: string | null;
}

export interface PlanVersionRead {
  artifact_id: string;
  run_id: string;
  version: number;
  content_hash: string;
  created_at: string;
  commit_sha: string | null;
  revision_round: number;
  plan: ImplementationPlan;
  validation: PlanValidationResult;
  warnings: string[];
  expires_at: string | null;
  approval: PlanApprovalSummary | null;
}

export interface TaskPlanRead {
  task_id: string;
  latest: PlanVersionRead;
  history: PlanVersionRead[];
}

export interface PlanDecisionRequest {
  decision: ApiPlanDecision;
  plan_version: number;
  plan_hash: string;
  comment?: string | null;
}

export interface PlanDecisionResponse {
  approval_id: string;
  task_id: string;
  run_id: string;
  plan_artifact_id: string | null;
  plan_version: number;
  plan_hash: string;
  status: string;
  decision: StoredPlanDecision;
  comment: string | null;
  decided_by: string | null;
  decided_at: string | null;
  expires_at: string | null;
  applied_at: string | null;
}

export interface Repository {
  id: string;
  installation_id: string;
  github_repo_id: number;
  owner: string;
  name: string;
  default_branch: string;
  language: string | null;
  is_private: boolean;
  size_kb: number;
  archived: boolean;
  is_active: boolean;
  synced_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface GitHubInstallUrlResponse {
  install_url: string;
  expires_in_seconds: number;
}

export interface GitHubSyncResponse {
  installation_id: string;
  github_installation_id: number;
  synced_count: number;
  deactivated_count: number;
  synced_at: string;
}

export interface RepositoryIssueLabel {
  name: string;
  color: string | null;
}

export interface RepositoryIssueSummary {
  number: number;
  title: string;
  state: "open" | "closed";
  labels: RepositoryIssueLabel[];
  author: string | null;
  html_url: string;
  updated_at: string;
  comments_count: number;
}

export interface RepositoryIssueListResponse {
  items: RepositoryIssueSummary[];
  page: number;
  per_page: number;
  has_next: boolean;
}

export interface RepositoryIssueComment {
  id: number;
  author: string | null;
  body: string;
  truncated: boolean;
  created_at: string;
  updated_at: string;
}

export interface RepositoryIssueDetail {
  number: number;
  title: string;
  body: string | null;
  body_truncated: boolean;
  state: "open" | "closed";
  labels: RepositoryIssueLabel[];
  author: string | null;
  url: string;
  updated_at: string;
  comments_count: number;
  comments_truncated: boolean;
  comments: RepositoryIssueComment[];
}

export interface AgentEvent {
  id: string;
  task_id?: string;
  run_id: string;
  seq?: number;
  agent: string;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface HealthResponse {
  status: string;
}

export interface ReadinessResponse {
  status: string;
  checks: Record<string, string>;
}

export interface ReadinessResult {
  httpStatus: number;
  data: ReadinessResponse;
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly code: string | null;
  readonly existingDecision: string | null;

  constructor(
    status: number,
    detail: string,
    code: string | null = null,
    existingDecision: string | null = null,
  ) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = code;
    this.existingDecision = existingDecision;
  }
}

// Phase 9 auth note: When real authentication replaces the Phase 1 dev user,
// use HTTP-only cookie sessions with CSRF protection (SameSite + CSRF token on mutations)
// because browser EventSource connections cannot send custom Authorization headers.
export function getApiBaseUrl(): string {
  const raw = process.env.NEXT_PUBLIC_API_BASE_URL;
  if (!raw || raw.trim().length === 0) {
    throw new Error("NEXT_PUBLIC_API_BASE_URL is not configured.");
  }
  return raw.trim().replace(/\/+$/, "");
}

function extractErrorInfo(
  body: unknown,
  fallback: string,
): { code: string | null; message: string; existingDecision: string | null } {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail.trim().length > 0) {
      return { code: null, message: detail, existingDecision: null };
    }
    if (typeof detail === "object" && detail !== null) {
      const maybeCode = (detail as { code?: unknown }).code;
      const maybeMessage = (detail as { message?: unknown }).message;
      const maybeExisting = (detail as { existing_decision?: unknown })
        .existing_decision;
      const code =
        typeof maybeCode === "string" && maybeCode.trim().length > 0
          ? maybeCode
          : null;
      const message =
        typeof maybeMessage === "string" && maybeMessage.trim().length > 0
          ? maybeMessage
          : fallback;
      const existingDecision =
        typeof maybeExisting === "string" && maybeExisting.trim().length > 0
          ? maybeExisting
          : null;
      return { code, message, existingDecision };
    }
  }
  return { code: null, message: fallback, existingDecision: null };
}

async function parseJsonSafe(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  headers?: Record<string, string>;
  body?: string;
}

export function readCsrfToken(): string | null {
  if (typeof document === "undefined") {
    return null;
  }
  const cookies = document.cookie.split(";");
  for (const name of ["__Host-csrf", "csrf_token"]) {
    for (const part of cookies) {
      const idx = part.indexOf("=");
      if (idx === -1) {
        continue;
      }
      const key = part.slice(0, idx).trim();
      if (key === name) {
        return decodeURIComponent(part.slice(idx + 1).trim());
      }
    }
  }
  return null;
}

async function requestJson<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const baseUrl = getApiBaseUrl();
  const method = options.method ?? "GET";
  const isUnsafe = method !== "GET";
  const csrfToken = isUnsafe ? readCsrfToken() : null;
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...(csrfToken ? { "X-CSRF-Token": csrfToken } : {}),
    ...options.headers,
  };

  const response = await fetch(`${baseUrl}${path}`, {
    method,
    cache: "no-store",
    credentials: "include",
    headers,
    body: options.body,
  });

  const body = await parseJsonSafe(response);
  if (!response.ok) {
    if (
      response.status === 401 &&
      typeof window !== "undefined" &&
      window.location.pathname !== "/login" &&
      window.location.pathname !== "/not-invited"
    ) {
      window.location.assign("/login?reason=session_expired");
    }
    const errorInfo = extractErrorInfo(
      body,
      `Request failed with HTTP ${response.status}`,
    );
    throw new ApiError(
      response.status,
      errorInfo.message,
      errorInfo.code,
      errorInfo.existingDecision,
    );
  }
  if (body === null) {
    throw new ApiError(response.status, "API returned an empty response body.");
  }
  return body as T;
}

export function getGithubLoginUrl(): string {
  return `${getApiBaseUrl()}/api/v1/auth/github/login`;
}

export function logout(): Promise<{ status: string }> {
  return requestJson<{ status: string }>("/api/v1/auth/logout", { method: "POST" });
}

export function getHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/health");
}

export async function getReady(): Promise<ReadinessResult> {
  const baseUrl = getApiBaseUrl();
  const response = await fetch(`${baseUrl}/ready`, {
    method: "GET",
    cache: "no-store",
    headers: {
      Accept: "application/json",
    },
  });

  const body = await parseJsonSafe(response);
  const isReadinessBody =
    typeof body === "object" &&
    body !== null &&
    "status" in body &&
    "checks" in body;

  if ((response.ok || response.status === 503) && isReadinessBody) {
    return {
      httpStatus: response.status,
      data: body as ReadinessResponse,
    };
  }

  throw new ApiError(
    response.status,
    extractErrorInfo(body, `Readiness check failed with HTTP ${response.status}`).message,
  );
}

export function listRepositories(
  limit = 50,
  offset = 0,
): Promise<PaginatedResponse<Repository>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return requestJson<PaginatedResponse<Repository>>(
    `/api/v1/repositories?${params.toString()}`,
  );
}

export function getGitHubInstallUrl(): Promise<GitHubInstallUrlResponse> {
  return requestJson<GitHubInstallUrlResponse>("/api/v1/github/install-url");
}

export function syncGitHubInstallation(
  installationId: string,
): Promise<GitHubSyncResponse> {
  return requestJson<GitHubSyncResponse>(
    `/api/v1/github/installations/${encodeURIComponent(installationId)}/sync`,
    { method: "POST" },
  );
}

export function listRepositoryIssues(
  repositoryId: string,
  state: "open" | "closed" | "all" = "open",
  page = 1,
  perPage = 20,
): Promise<RepositoryIssueListResponse> {
  const params = new URLSearchParams({
    state,
    page: String(page),
    per_page: String(perPage),
  });
  return requestJson<RepositoryIssueListResponse>(
    `/api/v1/repositories/${encodeURIComponent(repositoryId)}/issues?${params.toString()}`,
  );
}

export function getRepositoryIssueDetail(
  repositoryId: string,
  issueNumber: number,
): Promise<RepositoryIssueDetail> {
  return requestJson<RepositoryIssueDetail>(
    `/api/v1/repositories/${encodeURIComponent(repositoryId)}/issues/${issueNumber}`,
  );
}

export function createTask(
  repositoryId: string,
  issueNumber: number,
  idempotencyKey: string,
): Promise<Task> {
  return requestJson<Task>("/api/v1/tasks", {
    method: "POST",
    headers: {
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify({
      repository_id: repositoryId,
      issue_number: issueNumber,
    }),
  });
}

export type TaskStatusGroup = "waiting_for_me" | "running" | "finished" | "failed";

export interface TaskListFilters {
  status_group?: TaskStatusGroup;
  repository_id?: string;
  q?: string;
  cursor?: string;
}

export function listTasks(
  limit = 20,
  offset = 0,
  filters?: TaskListFilters,
): Promise<PaginatedResponse<Task>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (filters?.status_group) {
    params.set("status_group", filters.status_group);
  }
  if (filters?.repository_id) {
    params.set("repository_id", filters.repository_id);
  }
  if (filters?.q && filters.q.trim().length > 0) {
    params.set("q", filters.q.trim());
  }
  if (filters?.cursor) {
    params.set("cursor", filters.cursor);
  }
  return requestJson<PaginatedResponse<Task>>(`/api/v1/tasks?${params.toString()}`);
}

export function getTask(taskId: string): Promise<Task> {
  return requestJson<Task>(`/api/v1/tasks/${encodeURIComponent(taskId)}`);
}

export function listTaskEvents(
  taskId: string,
  limit = 50,
  offset = 0,
  afterSeq?: number,
): Promise<PaginatedResponse<AgentEvent>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (afterSeq !== undefined) {
    params.set("after_seq", String(afterSeq));
  }
  return requestJson<PaginatedResponse<AgentEvent>>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/events?${params.toString()}`,
  );
}

export function cancelTask(taskId: string): Promise<Task> {
  return requestJson<Task>(`/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`, {
    method: "POST",
  });
}

export function getTaskInvestigation(taskId: string): Promise<InvestigationReport> {
  return requestJson<InvestigationReport>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/investigation`,
  );
}

export function getTaskPlan(taskId: string): Promise<TaskPlanRead> {
  return requestJson<TaskPlanRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/plan`,
  );
}

export function decideTaskPlan(
  taskId: string,
  payload: PlanDecisionRequest,
): Promise<PlanDecisionResponse> {
  return requestJson<PlanDecisionResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/plan/decision`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export function getTaskDiff(taskId: string): Promise<TaskDiffRead> {
  return requestJson<TaskDiffRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/diff`,
  );
}

export function listTaskExecutions(
  taskId: string,
  limit = 100,
  offset = 0,
): Promise<PaginatedResponse<ToolExecutionRead>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return requestJson<PaginatedResponse<ToolExecutionRead>>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/executions?${params.toString()}`,
  );
}

export function getTaskVerification(taskId: string): Promise<TaskVerificationRead> {
  return requestJson<TaskVerificationRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/verification`,
  );
}

export type ApiFinalReviewDecision = "approve" | "reject" | "dismiss";
export type StoredFinalReviewDecision = "approved" | "rejected";
export type PRState = "draft" | "open" | "closed" | "merged";
export type PublishState =
  | "PENDING"
  | "COMMIT_CREATED"
  | "BRANCH_CREATED"
  | "PR_CREATED"
  | "FAILED";

export interface PRPreviewRead {
  title: string;
  body: string;
  branch_name: string;
  base_branch: string;
  repository_full_name: string;
}

export interface FinalReviewRead {
  task_id: string;
  run_id: string;
  verdict: VerificationOutcome;
  reasons: string[];
  pr_preview: PRPreviewRead;
  publish_warnings: string[];
  diff_hash: string;
  verification_hash: string;
  verification_result_hash: string;
  base_sha: string;
  expires_at: string | null;
  github_write_enabled: boolean;
  approval: PlanApprovalSummary | null;
}

export interface FinalReviewDecisionRequest {
  decision: ApiFinalReviewDecision;
  diff_hash: string;
  verification_hash: string;
  base_sha?: string;
  comment?: string | null;
}

export interface FinalReviewDecisionResponse {
  approval_id: string | null;
  task_id: string;
  run_id: string;
  diff_hash: string;
  verification_result_hash: string;
  base_sha: string;
  status: string;
  decision: StoredFinalReviewDecision;
  comment: string | null;
  decided_by: string | null;
  decided_at: string | null;
  expires_at: string | null;
  applied_at: string | null;
}

export interface PullRequestRead {
  id: string;
  task_id: string;
  run_id: string;
  repository_id: string;
  branch_name: string;
  base_sha: string;
  base_branch: string;
  commit_sha: string | null;
  tree_sha: string | null;
  pr_number: number | null;
  pr_node_id: string | null;
  pr_url: string | null;
  pr_state: PRState | null;
  publish_state: PublishState;
  failure_reason: string | null;
  last_error: string | null;
  attempts: number;
  head_modified_externally: boolean;
  merged_at: string | null;
  base_behind_by: number | null;
  created_at: string;
  updated_at: string;
}

export interface PullRequestRetryResponse {
  task_id: string;
  run_id: string;
  status: TaskStatus;
  current_stage: string | null;
  enqueued: boolean;
  pull_request: PullRequestRead | null;
}

export interface ReportPlanSummary {
  version: number;
  plan: ImplementationPlan;
  approved_by_id: string | null;
  approved_by_login: string | null;
  approved_at: string | null;
  approval_comment: string | null;
}

export interface ReportDiffSummary {
  base_sha: string;
  branch_name: string;
  files_changed: number;
  insertions: number;
  deletions: number;
  files: CodeDiffFileStat[];
  diff_text: string;
  truncated: boolean;
}

export interface ReportTotals {
  total_tokens: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  duration_seconds: number | null;
}

export interface TaskFinalReportRead {
  task: Task;
  repository: Repository;
  investigation: InvestigationReport | null;
  plan: ReportPlanSummary | null;
  changes: ReportDiffSummary | null;
  test_runs: TestRunResult[];
  verification: VerificationResult | null;
  pull_request: PullRequestRead | null;
  totals: ReportTotals;
  failures: string[];
  warnings: string[];
}

export function getFinalReview(taskId: string): Promise<FinalReviewRead> {
  return requestJson<FinalReviewRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/final-review`,
  );
}

export function decideFinalReview(
  taskId: string,
  payload: FinalReviewDecisionRequest,
): Promise<FinalReviewDecisionResponse> {
  return requestJson<FinalReviewDecisionResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/final-review/decision`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export function getTaskPullRequest(taskId: string): Promise<PullRequestRead> {
  return requestJson<PullRequestRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/pull-request`,
  );
}

export function refreshTaskPullRequest(taskId: string): Promise<PullRequestRead> {
  return requestJson<PullRequestRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/pull-request/refresh`,
    { method: "POST" },
  );
}

export function retryTaskPullRequest(
  taskId: string,
): Promise<PullRequestRetryResponse> {
  return requestJson<PullRequestRetryResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/pull-request/retry`,
    { method: "POST" },
  );
}

export function getTaskReport(taskId: string): Promise<TaskFinalReportRead> {
  return requestJson<TaskFinalReportRead>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/report`,
  );
}

export interface EventEnvelope {
  v: number;
  seq: number;
  id: string;
  task_id: string;
  run_id: string;
  type: string;
  stage: string | null;
  status: string | null;
  ts: string;
  data: Record<string, unknown>;
}

export interface TaskStateStreamPayload {
  task_id: string;
  status: TaskStatus;
  current_stage: string | null;
  failure_reason: string | null;
  pending_approval_id: string | null;
  pending_approval_type: string | null;
  pending_approval_expires_at: string | null;
  updated_at: string;
}

export interface UserSummaryStreamPayload {
  task_id: string;
  status: TaskStatus;
  current_stage: string | null;
  needs_attention: boolean;
  updated_at: string;
}

export interface FailureReasonInfo {
  code: string;
  title: string;
  plain_language_explanation: string;
  recommended_next_action: string;
  retryable: boolean;
  who_can_act: "user" | "system" | "admin";
}

export interface FailureReasonsResponse {
  items: FailureReasonInfo[];
}

export interface DashboardRepositorySummary {
  id: string;
  owner: string;
  name: string;
  default_branch: string;
  language: string | null;
  archived: boolean;
  size_kb: number;
  synced_at: string | null;
  supported: boolean;
  unsupported_reason: string | null;
  open_task_count: number;
  is_demo: boolean;
}

export type AttentionKind =
  | "plan_approval"
  | "final_review"
  | "retryable_pr_failure"
  | "needs_clarification";

export interface DashboardAttentionItem {
  task_id: string;
  repository_id: string;
  issue_number: number;
  issue_title: string | null;
  status: TaskStatus;
  current_stage: string | null;
  attention_kind: AttentionKind;
  approval_id: string | null;
  expires_at: string | null;
  failure_reason: string | null;
  updated_at: string;
  is_demo: boolean;
}

export interface DashboardPullRequestItem {
  id: string;
  task_id: string;
  repository_id: string;
  branch_name: string;
  pr_number: number | null;
  pr_url: string | null;
  pr_state: PRState | null;
  publish_state: PublishState;
  failure_reason: string | null;
  updated_at: string;
  merged_at: string | null;
}

export interface FailureReasonCount {
  failure_reason: string | null;
  count: number;
}

export interface DashboardMetrics30d {
  window_days: number;
  tasks_started: number;
  plans_approved: number;
  prs_created: number;
  tasks_completed: number;
  tasks_failed: number;
  tasks_cancelled: number;
  failures_by_reason: FailureReasonCount[];
}

export interface DashboardSummaryResponse {
  repositories: DashboardRepositorySummary[];
  attention_tasks: DashboardAttentionItem[];
  recent_tasks: Task[];
  recent_pull_requests: DashboardPullRequestItem[];
  metrics_30d: DashboardMetrics30d;
}

export interface LlmUsageBreakdownItem {
  key: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  latency_ms: number;
  estimated_cost_usd: number | null;
}

export interface StageDurationItem {
  stage: string;
  duration_ms: number;
}

export interface TaskUsageResponse {
  task_id: string;
  total_calls: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  estimated_cost_usd: number | null;
  by_node: LlmUsageBreakdownItem[];
  by_model: LlmUsageBreakdownItem[];
  stage_durations: StageDurationItem[];
}

export interface LlmModelLimits {
  rpm: number;
  rpd: number;
  tpm: number;
  tpd: number;
}

export interface LlmModelUsage24h {
  model: string;
  role: string | null;
  requests_24h: number;
  input_tokens_24h: number;
  output_tokens_24h: number;
  reasoning_tokens_24h: number;
  total_tokens_24h: number;
  limits: LlmModelLimits | null;
}

export interface LlmUsage24hResponse {
  is_local_estimate: true;
  label: "local_estimate";
  window_hours: number;
  models: LlmModelUsage24h[];
}

export function getFailureReasons(): Promise<FailureReasonsResponse> {
  return requestJson<FailureReasonsResponse>("/api/v1/meta/failure-reasons");
}

export function getDashboardSummary(): Promise<DashboardSummaryResponse> {
  return requestJson<DashboardSummaryResponse>("/api/v1/dashboard/summary");
}

export function getTaskUsage(taskId: string): Promise<TaskUsageResponse> {
  return requestJson<TaskUsageResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/usage`,
  );
}

export function getLlmUsage24h(): Promise<LlmUsage24hResponse> {
  return requestJson<LlmUsage24hResponse>("/api/v1/usage/llm");
}

export function getTaskStreamUrl(taskId: string, afterSeq?: number): string {
  const base = getApiBaseUrl();
  const suffix =
    afterSeq !== undefined && afterSeq > 0
      ? `?after_seq=${encodeURIComponent(String(afterSeq))}`
      : "";
  return `${base}/api/v1/tasks/${encodeURIComponent(taskId)}/stream${suffix}`;
}

export function getUserStreamUrl(): string {
  return `${getApiBaseUrl()}/api/v1/stream`;
}
