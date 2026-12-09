import { expect, test, type Page } from "@playwright/test";

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";

async function seedPublicWorkspace(page: Page) {
  await page.addInitScript(() => {
    window.sessionStorage.setItem(
      "oidc.user:http://localhost:8081/realms/aibox:ai-box-web",
      JSON.stringify({
        access_token: "visual-test-token",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: "http://localhost:8081/realms/aibox",
          aud: "ai-box-web",
          sub: "visual-admin",
          preferred_username: "visual-admin",
        },
        expires_at: 4_102_444_800,
      }),
    );
  });

  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "示範使用者",
        tenant_id: "00000000-0000-0000-0000-000000000001",
        membership_id: "00000000-0000-0000-0000-000000000005",
        membership_status: "ACTIVE",
        department_id: null,
        roles: ["TENANT_ADMIN"],
        identity_provider: "KEYCLOAK",
        authentication_assurance: "STANDARD",
      }),
    });
  });
  await page.route("**/api/v1/tenant", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        tenant_id: "00000000-0000-0000-0000-000000000001",
        name: "示範企業",
        status: "ACTIVE",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/current", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        knowledge_base_id: "00000000-0000-0000-0000-000000000010",
        name: "企業知識庫",
        status: "ACTIVE",
      }),
    });
  });
}

for (const viewport of [
  { width: 1366, height: 768 },
  { width: 1440, height: 900 },
  { width: 1920, height: 1080 },
]) {
  test(`workspace shell is stable at ${viewport.width}x${viewport.height}`, async ({ page }, testInfo) => {
    test.skip(!publicDemoMode, "Visual workspace requires the public demo bundle");
    await page.setViewportSize(viewport);
    await seedPublicWorkspace(page);
    await page.goto("/");

    const shell = page.locator(".aibox-workspace-shell");
    await expect(shell).toBeVisible();
    await expect(page.getByRole("heading", { name: "你好，示範使用者" })).toBeVisible();
    await expect(page.getByLabel("向企業知識提問")).toBeVisible();
    await expect(page.getByRole("complementary", { name: "工作空間資訊" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    await page.screenshot({
      path: testInfo.outputPath(`workspace-${viewport.width}x${viewport.height}.png`),
      fullPage: true,
    });
  });
}

test("workspace rail stacks and sidebar collapses below 1100px", async ({ page }) => {
  test.skip(!publicDemoMode, "Responsive workspace requires the public demo bundle");
  await page.setViewportSize({ width: 1024, height: 768 });
  await seedPublicWorkspace(page);
  await page.goto("/");

  const main = page.locator(".aibox-workspace-main");
  const rail = page.getByRole("complementary", { name: "工作空間資訊" });
  const sidebar = page.locator(".aibox-workspace-sidebar");
  await expect(sidebar).toHaveClass(/ant-layout-sider-collapsed/u);
  expect((await sidebar.boundingBox())?.width).toBe(72);
  await expect(page.locator(".aibox-workspace-brand-copy")).toBeHidden();
  await expect(page.locator(".aibox-workspace-tenant")).toBeHidden();
  const mainBox = await main.boundingBox();
  const railBox = await rail.boundingBox();
  expect(mainBox).not.toBeNull();
  expect(railBox).not.toBeNull();
  expect(railBox!.y).toBeGreaterThan(mainBox!.y);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("workspace keeps the desktop sidebar at the 1100px boundary", async ({ page }) => {
  test.skip(!publicDemoMode, "Responsive workspace requires the public demo bundle");
  await page.setViewportSize({ width: 1100, height: 768 });
  await seedPublicWorkspace(page);
  await page.goto("/");

  const sidebar = page.locator(".aibox-workspace-sidebar");
  await expect(sidebar).not.toHaveClass(/ant-layout-sider-collapsed/u);
  expect((await sidebar.boundingBox())?.width).toBe(232);
  await expect(page.locator(".aibox-workspace-brand-copy")).toBeVisible();
  await expect(page.locator(".aibox-workspace-tenant")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});
