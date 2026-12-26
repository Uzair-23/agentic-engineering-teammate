import { expect, test } from "@playwright/test";

const MOCK_CATALOG = {
  items: [
    {
      code: "SANDBOX_TIMEOUT",
      title: "Sandbox Command Timeout",
      plain_language_explanation: "A sandbox command exceeded its time limit.",
      recommended_next_action: "Narrow the test scope and start a new task.",
      retryable: true,
      who_can_act: "user",
    },
  ],
};

function makeTask(
  id: string,
  status: string,
  stage: string,
  failureReason: string | null = null,
) {
  return {
    id,
    repository_id: "repo-1",
    issue_number: 42,
    issue_title: `Mock task (${status})`,
    issue_url: "https://github.com/org/repo/issues/42",
    status,
    current_stage: stage,
    failure_reason: failureReason,
    created_by: "user-1",
    idempotency_key: `key-${id}`,
    is_demo: true,
    created_at: "2026-12-26T10:00:00Z",
    updated_at: "2026-12-26T10:05:00Z",
    run_summary: { llm_calls: 2, tokens: 1200, model: "openai/gpt-oss-120b" },
    coding_summary: null,
    verification_summary: null,
  };
}

function emptyUsage(taskId: string) {
  return {
    task_id: taskId,
    total_calls: 1,
    input_tokens: 800,
    output_tokens: 400,
    reasoning_tokens: 0,
    total_tokens: 1200,
    total_latency_ms: 420,
    estimated_cost_usd: null,
    by_node: [],
    by_model: [],
    stage_durations: [],
  };
}

test.describe("Task workflows (offline mocked API)", () => {
  test.beforeEach(async ({ page }) => {
    await page.route("**/api/v1/meta/failure-reasons", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_CATALOG),
      }),
    );
    await page.route("**/api/v1/dashboard/summary", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          repositories: [
            {
              id: "repo-1",
              owner: "org",
              name: "py-repo",
              default_branch: "main",
              language: "Python",
              archived: false,
              size_kb: 128,
              synced_at: "2026-12-26T10:00:00Z",
              supported: true,
              unsupported_reason: null,
              open_task_count: 1,
              is_demo: true,
            },
          ],
          attention_tasks: [
            {
              task_id: "t-plan",
              repository_id: "repo-1",
              issue_number: 42,
              issue_title: "Mock task (AWAITING_PLAN_APPROVAL)",
              status: "AWAITING_PLAN_APPROVAL",
              current_stage: "await_plan_approval",
              attention_kind: "plan_approval",
              approval_id: "app-1",
              expires_at: "2026-12-27T10:00:00Z",
              failure_reason: null,
              updated_at: "2026-12-26T10:05:00Z",
              is_demo: true,
            },
          ],
          recent_tasks: [makeTask("t-running", "CODING", "CODING")],
          recent_pull_requests: [],
          metrics_30d: {
            window_days: 30,
            tasks_started: 4,
            plans_approved: 3,
            prs_created: 2,
            tasks_completed: 2,
            tasks_failed: 1,
            tasks_cancelled: 0,
            failures_by_reason: [
              { failure_reason: "SANDBOX_TIMEOUT", count: 1 },
            ],
          },
        }),
      }),
    );
    await page.route("**/api/v1/usage/llm", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          is_local_estimate: true,
          label: "local_estimate",
          window_hours: 24,
          models: [],
        }),
      }),
    );
    await page.route("**/api/v1/stream*", (route) =>
      route.fulfill({
        status: 503,
        contentType: "text/plain",
        body: "stream unavailable",
      }),
    );
    await page.route("**/api/v1/tasks/**", (route) => {
      const pathname = new URL(route.request().url()).pathname;
      const parts = pathname.split("/").filter(Boolean); // ["api","v1","tasks", id, ...sub]
      const taskId = parts[3] ?? "";
      const sub = parts.slice(4).join("/");

      if (sub === "") {
        if (taskId === "t-running") {
          return route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify(makeTask("t-running", "CODING", "CODING")),
          });
        }
        if (taskId === "t-plan") {
          return route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify(
              makeTask("t-plan", "AWAITING_PLAN_APPROVAL", "await_plan_approval"),
            ),
          });
        }
        if (taskId === "t-final") {
          return route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify(
              makeTask("t-final", "AWAITING_HUMAN_REVIEW", "REVIEWING"),
            ),
          });
        }
        if (taskId === "t-failed") {
          return route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify(
              makeTask("t-failed", "FAILED", "TESTING", "SANDBOX_TIMEOUT"),
            ),
          });
        }
      }

      if (sub === "events") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ items: [], total: 0, limit: 100, offset: 0 }),
        });
      }
      if (sub === "usage") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(emptyUsage(taskId)),
        });
      }
      if (sub === "stream") {
        return route.fulfill({
          status: 503,
          contentType: "text/plain",
          body: "stream unavailable",
        });
      }
      if (sub === "plan" && taskId === "t-plan") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            task_id: "t-plan",
            latest: {
              artifact_id: "art-1",
              run_id: "run-1",
              version: 1,
              content_hash: "a".repeat(64),
              commit_sha: "b".repeat(40),
              revision_round: 0,
              created_at: "2026-12-26T10:02:00Z",
              warnings: [],
              expires_at: "2026-12-27T10:00:00Z",
              plan: {
                objective: "Fix parser",
                summary: "Add empty guard",
                steps: [
                  {
                    id: "s1",
                    type: "modify",
                    description: "Edit parser",
                    files: ["parser.py"],
                  },
                ],
                files_to_change: [
                  { path: "parser.py", change: "modify", reason: "Guard" },
                ],
                tests: [
                  {
                    path: "test_parser.py",
                    action: "update",
                    description: "Test empty",
                  },
                ],
                test_commands: ["pytest -q"],
                risks: [],
                assumptions: [],
              },
              validation: {
                valid: true,
                blocking_errors: [],
                warnings: [],
                repair_attempts: 0,
              },
              approval: {
                approval_id: "app-1",
                status: "pending",
                decision: null,
                comment: null,
                decided_by: null,
                decided_at: null,
                expires_at: "2026-12-27T10:00:00Z",
                applied_at: null,
              },
            },
            history: [],
          }),
        });
      }

      return route.fulfill({
        status: 404,
        contentType: "application/json",
        body: '{"detail":"not found"}',
      });
    });
  });

  test("dashboard, running task, plan approval, final review, failed task, and reconnecting stream", async ({
    page,
  }) => {
    // 1. Dashboard
    await page.goto("/");
    await expect(page.getByText("Needs your attention (1)")).toBeVisible();
    await expect(page.getByText("2 / 4")).toBeVisible();

    // 2. Running task + reconnecting stream
    await page.goto("/tasks/t-running");
    await expect(page.getByText("Mock task (CODING)")).toBeVisible();
    await expect(page.getByText(/Reconnecting\.\.\.|Polling/)).toBeVisible();

    // 3. Plan approval task
    await page.goto("/tasks/t-plan");
    await expect(page.getByText("Plan approval needed")).toBeVisible();
    await page.getByRole("button", { name: "Go to Plan" }).click();
    await expect(page.getByText("Fix parser")).toBeVisible();

    // 4. Final review task
    await page.goto("/tasks/t-final");
    await expect(page.getByText("Final review needed")).toBeVisible();
    await page.getByRole("button", { name: "Go to Pull request" }).click();
    await expect(
      page.getByRole("tab", { name: "Pull request" }),
    ).toHaveAttribute("aria-selected", "true");

    // 5. Failed task
    await page.goto("/tasks/t-failed");
    await expect(page.getByText("Task Failed")).toBeVisible();
    await expect(
      page.getByText("Sandbox Command Timeout").first(),
    ).toBeVisible();
  });
});
