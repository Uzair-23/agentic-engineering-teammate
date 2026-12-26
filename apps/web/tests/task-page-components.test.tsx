import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ActionNeededBanner } from "@/components/action-needed-banner";
import { TaskFailurePanel } from "@/components/task-failure-panel";
import {
  parseTaskTabHash,
  TaskTabs,
  type TaskTabDefinition,
} from "@/components/task-tabs";
import { TaskTimeline } from "@/components/task-timeline";
import type {
  AgentEvent,
  FailureReasonInfo,
  Task,
  ToolExecutionRead,
} from "@/lib/api";

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: "task-1",
    repository_id: "repo-1",
    issue_number: 42,
    issue_title: "Fix parser crash",
    issue_url: "https://github.com/org/repo/issues/42",
    status: "ANALYZING",
    current_stage: "ANALYZING",
    failure_reason: null,
    created_by: "user-1",
    idempotency_key: "key-1",
    created_at: "2026-12-26T10:00:00Z",
    updated_at: "2026-12-26T10:05:00Z",
    ...overrides,
  };
}

describe("ActionNeededBanner", () => {
  it("renders plan approval banner with expiry and jumps to plan tab", () => {
    const onJump = vi.fn();
    const future = new Date(Date.now() + 2 * 3600_000).toISOString();
    render(
      <ActionNeededBanner
        task={makeTask({ status: "AWAITING_PLAN_APPROVAL" })}
        expiresAt={future}
        onJumpToTab={onJump}
      />,
    );
    expect(screen.getByText("Plan approval needed")).toBeInTheDocument();
    expect(screen.getByText(/remaining/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to Plan" }));
    expect(onJump).toHaveBeenCalledWith("plan");
  });

  it("renders final review, clarification, and pr retry banners", () => {
    const onJump = vi.fn();
    const { rerender } = render(
      <ActionNeededBanner
        task={makeTask({ status: "AWAITING_HUMAN_REVIEW", current_stage: "REVIEWING" })}
        onJumpToTab={onJump}
      />,
    );
    expect(screen.getByText("Final review needed")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to Pull request" }));
    expect(onJump).toHaveBeenCalledWith("pull-request");

    rerender(
      <ActionNeededBanner
        task={makeTask({ status: "AWAITING_HUMAN_REVIEW", current_stage: "ANALYZING" })}
        onJumpToTab={onJump}
      />,
    );
    expect(screen.getByText("Clarification requested")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to Evidence" }));
    expect(onJump).toHaveBeenCalledWith("evidence");

    rerender(
      <ActionNeededBanner
        task={makeTask({ status: "CREATING_PR", current_stage: "pr_retry_available" })}
        onJumpToTab={onJump}
      />,
    );
    expect(screen.getByText("Pull request retry available")).toBeInTheDocument();
  });
});

describe("TaskTabs", () => {
  const tabs: TaskTabDefinition[] = [
    { id: "overview", label: "Overview" },
    { id: "timeline", label: "Timeline", badge: 3 },
    { id: "plan", label: "Plan" },
  ];

  it("supports keyboard ArrowRight/ArrowLeft/Home/End navigation and hash parsing", () => {
    expect(parseTaskTabHash("#timeline")).toBe("timeline");
    expect(parseTaskTabHash("#unknown")).toBe("overview");

    const onSelect = vi.fn();
    render(
      <TaskTabs tabs={tabs} activeTab="overview" onSelectTab={onSelect} />,
    );
    const firstTab = screen.getByRole("tab", { name: "Overview" });
    fireEvent.keyDown(firstTab, { key: "ArrowRight" });
    expect(onSelect).toHaveBeenCalledWith("timeline");
    fireEvent.keyDown(firstTab, { key: "End" });
    expect(onSelect).toHaveBeenCalledWith("plan");
    fireEvent.keyDown(firstTab, { key: "ArrowLeft" });
    expect(onSelect).toHaveBeenCalledWith("plan");
    fireEvent.keyDown(firstTab, { key: "Home" });
    expect(onSelect).toHaveBeenCalledWith("overview");
  });
});

describe("TaskTimeline", () => {
  it("groups by stage, filters events, expands tool/LLM details, and paginates", () => {
    const events: AgentEvent[] = Array.from({ length: 55 }, (_, i) => ({
      id: `ev-${i + 1}`,
      run_id: "run-1",
      seq: i + 1,
      agent: "worker",
      event_type: i === 53 ? "llm_call" : i === 54 ? "task_failed" : "tool_call",
      payload:
        i === 53
          ? {
              stage: "ANALYZING",
              model: "openai/gpt-oss-120b",
              total_tokens: 1200,
              latency_ms: 450,
            }
          : i === 54
            ? { stage: "TESTING", outcome: "error" }
            : { stage: "CODING", tool_name: "run_allowed_command" },
      created_at: "2026-12-26T10:00:00Z",
    }));

    const executions: ToolExecutionRead[] = [
      {
        id: "exec-1",
        run_id: "run-1",
        tool_name: "run_allowed_command",
        operation: "pytest",
        command: "pytest -q",
        target_paths: [],
        status: "failed",
        exit_code: 1,
        stdout: "1 failed",
        stderr: "AssertionError: boom",
        output_truncated: false,
        duration_ms: 210,
        resource_usage: null,
        error_code: null,
        created_at: "2026-12-26T10:00:00Z",
      },
    ];

    render(
      <TaskTimeline
        events={events}
        executions={executions}
        stageDurations={[{ stage: "CODING", duration_ms: 1500 }]}
      />,
    );

    // Pagination banner shows 50 of 55
    expect(screen.getByText(/Showing latest 50 of 55 events/)).toBeInTheDocument();
    expect(screen.getByText(/Load 5 older events/)).toBeInTheDocument();
    expect(screen.getByText("openai/gpt-oss-120b")).toBeInTheDocument();

    // Filter errors only
    fireEvent.click(screen.getByRole("button", { name: "Errors only" }));
    expect(screen.getByRole("button", { name: /task_failed/ })).toBeInTheDocument();
    expect(screen.queryByText("openai/gpt-oss-120b")).not.toBeInTheDocument();

    // Filter LLM calls
    fireEvent.click(screen.getByRole("button", { name: "LLM calls" }));
    expect(screen.getByText("openai/gpt-oss-120b")).toBeInTheDocument();

    // Back to All and expand a tool call
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    const toolButtons = screen.getAllByRole("button", { name: /tool_call/ });
    fireEvent.click(toolButtons[0]);
    expect(screen.getByText(/AssertionError: boom/)).toBeInTheDocument();
  });
});

describe("TaskFailurePanel", () => {
  it("displays last successful stage, catalog explanation, last events, and log excerpt", () => {
    const catalog: Record<string, FailureReasonInfo> = {
      SANDBOX_TIMEOUT: {
        code: "SANDBOX_TIMEOUT",
        title: "Sandbox Command Timeout",
        plain_language_explanation: "The pytest run exceeded its time limit.",
        recommended_next_action: "Narrow the test scope.",
        retryable: true,
        who_can_act: "user",
      },
    };
    const task = makeTask({
      status: "FAILED",
      current_stage: "TESTING",
      failure_reason: "SANDBOX_TIMEOUT",
    });
    const events: AgentEvent[] = [
      {
        id: "e1",
        run_id: "r1",
        agent: "worker",
        event_type: "node_transition",
        payload: { to_stage: "CODING", status: "ok" },
        created_at: "2026-12-26T10:01:00Z",
      },
      {
        id: "e2",
        run_id: "r1",
        agent: "worker",
        event_type: "sandbox_timeout",
        payload: {},
        created_at: "2026-12-26T10:03:00Z",
      },
    ];
    const executions: ToolExecutionRead[] = [
      {
        id: "ex1",
        run_id: "r1",
        tool_name: "run_allowed_command",
        operation: null,
        command: "pytest",
        target_paths: [],
        status: "timeout",
        exit_code: 124,
        stdout: "",
        stderr: "Timed out after 120s",
        output_truncated: false,
        duration_ms: 120000,
        resource_usage: null,
        error_code: "SANDBOX_TIMEOUT",
        created_at: "2026-12-26T10:03:00Z",
      },
    ];

    render(
      <TaskFailurePanel
        task={task}
        events={events}
        executions={executions}
        catalog={catalog}
      />,
    );

    expect(screen.getByText(/Stopped at: TESTING/)).toBeInTheDocument();
    expect(screen.getByText(/last successful: CODING/)).toBeInTheDocument();
    expect(screen.getByText("Sandbox Command Timeout")).toBeInTheDocument();
    expect(screen.getByText(/Timed out after 120s/)).toBeInTheDocument();
  });
});
