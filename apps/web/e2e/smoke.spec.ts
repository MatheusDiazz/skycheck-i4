import { test, expect } from "@playwright/test";

test("page loads with the prototype banner", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("alert")).toContainText("Prototype. Not for real flight decisions.");
  await expect(page.getByText("SkyCheck I-4")).toBeVisible();
});
