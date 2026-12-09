import { expect, test, type Page } from "@playwright/test";

async function setup(page: Page, roles: string[], status = 200, rowCount = 1) {
  const authority = process.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
  await page.addInitScript(({ authority }) => {
    sessionStorage.setItem(`oidc.user:${authority}:ai-box-web`, JSON.stringify({
      access_token: "security-test-token", token_type: "Bearer", scope: "openid profile",
      profile: { iss: authority, aud: "ai-box-web", sub: "security-test-user" },
      expires_at: 4102444800,
    }));
  }, { authority });
  let reads = 0;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/api/v1/me") body = {
      user_id: "security-user", display_name: "測試管理員", tenant_id: "tenant-a",
      membership_id: "member-a", membership_status: "ACTIVE", department_id: null,
      roles, identity_provider: "KEYCLOAK", authentication_assurance: "STANDARD",
    };
    if (path === "/api/v1/tenant") body = { tenant_id: "tenant-a", name: "測試企業", status: "ACTIVE" };
    if (path === "/api/v1/knowledge-bases/current") body = { knowledge_base_id: "kb-a", name: "知識庫", status: "ACTIVE" };
    if (path === "/api/v1/identity/line-link") body = { linked: false };
    if (path === "/api/v1/capabilities/line-account-link") body = { enabled: false };
    if (path === "/api/v1/admin/security/events") {
      reads++;
      expect(route.request().headers().authorization).toBe("Bearer security-test-token");
      body = status === 200 ? { events: Array.from({ length: rowCount }, (_, index) => ({
        event_id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`, user_id: "member-a",
        user_display_name: "測試員工", channel: "LINE", occurred_at: "2026-10-01T12:00:00Z",
        resource_class: "knowledge_base", requested_scope: "KNOWLEDGE_QUERY",
        sensitivity: "STANDARD", decision: "DENIED", count: 1, severity: "INFO", trace_id: null,
      })), has_more: false } : { detail: "只有租戶管理員可查看安全事件。" };
      await route.fulfill({ status, json: body });
    } else await route.fulfill({ status: 200, json: body });
  });
  return () => reads;
}

test("admin views safe event columns and explicitly refreshes", async ({ page }) => {
  test.skip(process.env.VITE_PUBLIC_DEMO_MODE !== "true", "public bundle required");
  const reads = await setup(page, ["TENANT_ADMIN"]);
  await page.goto("/");
  await page.getByRole("menuitem", { name: "安全事件" }).click();
  await expect(page.getByRole("cell", { name: "測試員工", exact: true })).toBeVisible();
  for (const name of ["使用者", "通道", "時間", "資源類型", "Scope", "敏感度", "決策", "事件數", "嚴重度"]) {
    await expect(page.getByRole("columnheader", { name, exact: true })).toBeVisible();
  }
  expect(reads()).toBe(1);
  await page.getByRole("button", { name: "重新讀取安全事件" }).click();
  await expect.poll(reads).toBe(2);
  await expect(page.getByText("確認警示", { exact: true })).toHaveCount(0);
});

test("desktop security refresh has an unobstructed pointer target", async ({ page }) => {
  test.skip(process.env.VITE_PUBLIC_DEMO_MODE !== "true", "public bundle required");
  await page.setViewportSize({ width: 1440, height: 900 });
  const reads = await setup(page, ["TENANT_ADMIN"], 200, 50);
  await page.goto("/");
  await page.getByRole("menuitem", { name: "安全事件" }).click();
  await expect.poll(reads).toBe(1);
  const refresh = page.getByRole("button", { name: "重新讀取安全事件" });
  await expect(refresh).toBeEnabled();
  expect(await refresh.evaluate(button => {
    const box = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
  })).toBe(true);
  const context = page.getByRole("complementary", { name: "工作空間資訊" });
  await expect(context).toBeVisible();
  await refresh.click();
  await expect.poll(reads).toBe(2);
  await expect(context).toBeVisible();
  expect(reads()).toBe(2);
});

test("member never exposes security navigation or requests events", async ({ page }) => {
  test.skip(process.env.VITE_PUBLIC_DEMO_MODE !== "true", "public bundle required");
  const reads = await setup(page, ["MEMBER"]);
  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: /知識庫$/ })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "安全事件" })).toHaveCount(0);
  expect(reads()).toBe(0);
});

test("API denial is shown as unavailable without stale rows", async ({ page }) => {
  test.skip(process.env.VITE_PUBLIC_DEMO_MODE !== "true", "public bundle required");
  await setup(page, ["TENANT_ADMIN"], 403);
  await page.goto("/");
  await page.getByRole("menuitem", { name: "安全事件" }).click();
  await expect(page.getByText("安全事件讀取失敗", { exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "測試員工", exact: true })).toHaveCount(0);
});
