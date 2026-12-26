import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AppShell } from "@/components/app-shell";
import { FailureExplanation } from "@/components/failure-explanation";
import { StatusBadge } from "@/components/status-badge";
import type { FailureReasonInfo, TaskStatus } from "@/lib/api";

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    getDashboardSummary: vi.fn(async () => ({
      repositories: [],
      attention_tasks: [
        {
          task_id: "t-1",
          repository_id: "r-1",
          issue_number: 1,
          issue_title: "Fix bug",
          status: "AWAITING_PLAN_APPROVAL",
          current_stage: "await_plan_approval",
          attention_kind: "plan_approval",
          approval_id: "a-1",
          expires_at: null,
          failure_reason: null,
          updated_at: "2026-12-26T12:00:00Z",
          is_demo: true,
        },
        {
          task_id: "t-2",
          repository_id: "r-1",
          issue_number: 2,
          issue_title: "Review PR",
          status: "AWAITING_HUMAN_REVIEW",
          current_stage: "REVIEWING",
          attention_kind: "final_review",
          approval_id: "a-2",
          expires_at: null,
          failure_reason: null,
          updated_at: "2026-12-26T12:00:00Z",
          is_demo: true,
        },
      ],
      recent_tasks: [],
      recent_pull_requests: [],
      metrics_30d: {
        window_days: 30,
        tasks_started: 2,
        plans_approved: 1,
        prs_created: 0,
        tasks_completed: 0,
        tasks_failed: 0,
        tasks_cancelled: 0,
        failures_by_reason: [],
      },
    })),
    getUserStreamUrl: () => {
      throw new Error("disabled in unit test");
    },
  };
});

describe("StatusBadge", () => {
  it("renders text and an svg icon for every status", () => {
    const statuses: TaskStatus[] = [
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
      "COMPLETED",
      "FAILED",
      "CANCELLED",
    ];

    for (const status of statuses) {
      const { container, unmount } = render(<StatusBadge status={status} />);
      expect(container.querySelector("svg")).not.toBeNull();
      expect(container.textContent?.trim().length).toBeGreaterThan(0);
      unmount();
    }
  });
});

describe("FailureExplanation", () => {
  const catalog: Record<string, FailureReasonInfo> = {
    SANDBOX_TIMEOUT: {
      code: "SANDBOX_TIMEOUT",
      title: "Sandbox Command Timeout",
      plain_language_explanation: "The pytest run exceeded its time limit.",
      recommended_next_action: "Narrow the test scope and submit a new task.",
      retryable: true,
      who_can_act: "user",
    },
  };

  it("renders known failure catalog details", () => {
    render(<FailureExplanation code="SANDBOX_TIMEOUT" catalog={catalog} />);
    expect(screen.getByText("Sandbox Command Timeout")).toBeInTheDocument();
    expect(
      screen.getByText("The pytest run exceeded its time limit."),
    ).toBeInTheDocument();
    expect(screen.getByText("Retryable")).toBeInTheDocument();
  });

  it("renders generic fallback and logs warning for unknown codes", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    render(<FailureExplanation code="MYSTERY_CODE" catalog={catalog} />);
    expect(screen.getByText("Task Failed (MYSTERY_CODE)")).toBeInTheDocument();
    expect(warnSpy).toHaveBeenCalledWith(
      "Unknown failure_reason code:",
      "MYSTERY_CODE",
    );
    warnSpy.mockRestore();
  });
});

describe("AppShell", () => {
  it("renders skip link, nav links, attention badge, and updates document.title", async () => {
    render(
      <AppShell>
        <div>Body content</div>
      </AppShell>,
    );

    expect(screen.getByText("Skip to main content")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Dashboard" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Repositories" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Tasks" })).toBeInTheDocument();

    const badge = await screen.findByRole("link", {
      name: "Needs your attention: 2",
    });
    expect(badge).toBeInTheDocument();
    expect(document.title).toBe("(2) Agentic Teammate");
  });
});
