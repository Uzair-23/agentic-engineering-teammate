import { expect, test } from "@playwright/test";

test.describe("Frontend smoke suite", () => {
  test("security headers are present and dashboard renders demo data", async ({
    page,
  }) => {
    const response = await page.goto("/");
    expect(response).not.toBeNull();
    const headers = response!.headers();
    expect(headers["x-frame-options"]).toBe("DENY");
    expect(headers["x-content-type-options"]).toBe("nosniff");
    expect(headers["referrer-policy"]).toBe("strict-origin-when-cross-origin");
    expect(headers["content-security-policy"]).toContain("frame-ancestors 'none'");

    await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
    await expect(page.getByText(/Needs your attention \(\d+\)/)).toBeVisible();
    await expect(page.getByText(/30-day success & failure summary/)).toBeVisible();
    await expect(page.getByText("Local estimate")).toBeVisible();
  });

  test("tasks list filters and responsive widths have no horizontal overflow", async ({
    page,
  }) => {
    await page.goto("/tasks");
    await expect(page.getByRole("heading", { name: "Tasks" })).toBeVisible();
    await expect(page.getByLabel("Status group")).toBeVisible();

    for (const width of [360, 768, 1280]) {
      await page.setViewportSize({ width, height: 800 });
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
      );
      expect(overflow).toBe(false);
    }
  });
});
