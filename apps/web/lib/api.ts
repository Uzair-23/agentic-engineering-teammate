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
}

export interface Task {
  id: string;
  repository_id: string;
  issue_number: number;
  status: TaskStatus;
  current_stage: string | null;
  failure_reason: string | null;
  created_by: string;
  idempotency_key: string;
  created_at: string;
  updated_at: string;
}

export interface AgentEvent {
  id: string;
  run_id: string;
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

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export function getApiBaseUrl(): string {
  const raw = process.env.NEXT_PUBLIC_API_BASE_URL;
  if (!raw || raw.trim().length === 0) {
    throw new Error("NEXT_PUBLIC_API_BASE_URL is not configured.");
  }
  return raw.trim().replace(/\/+$/, "");
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail.trim().length > 0) {
      return detail;
    }
  }
  return fallback;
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

async function requestJson<T>(path: string): Promise<T> {
  const baseUrl = getApiBaseUrl();
  const response = await fetch(`${baseUrl}${path}`, {
    method: "GET",
    cache: "no-store",
    headers: {
      Accept: "application/json",
    },
  });

  const body = await parseJsonSafe(response);
  if (!response.ok) {
    throw new ApiError(
      response.status,
      extractErrorDetail(body, `Request failed with HTTP ${response.status}`),
    );
  }
  if (body === null) {
    throw new ApiError(response.status, "API returned an empty response body.");
  }
  return body as T;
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
    extractErrorDetail(body, `Readiness check failed with HTTP ${response.status}`),
  );
}

export function listTasks(
  limit = 20,
  offset = 0,
): Promise<PaginatedResponse<Task>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return requestJson<PaginatedResponse<Task>>(`/api/v1/tasks?${params.toString()}`);
}

export function getTask(taskId: string): Promise<Task> {
  return requestJson<Task>(`/api/v1/tasks/${encodeURIComponent(taskId)}`);
}

export function listTaskEvents(
  taskId: string,
  limit = 50,
  offset = 0,
): Promise<PaginatedResponse<AgentEvent>> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return requestJson<PaginatedResponse<AgentEvent>>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/events?${params.toString()}`,
  );
}
