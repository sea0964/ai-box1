import { expect, test, type Page } from "@playwright/test";

const reminder = { reminder_id: "11111111-1111-4111-8111-111111111111", reminder_text: "核對保固文件", timezone: "Asia/Taipei", scheduled_for: "2099-11-01T01:30:00Z", status: "SCHEDULED", created_at: "2026-10-03T00:00:00Z", updated_at: "2026-10-03T00:00:00Z" };
const scheduled = { run_id: "22222222-2222-4222-8222-222222222222", reminder_id: reminder.reminder_id, trigger: "SCHEDULED", status: "PENDING", scheduled_for: reminder.scheduled_for, started_at: null, finished_at: null, execution_attempt: 0, error_code: null };
const manual = { ...scheduled, run_id: "33333333-3333-4333-8333-333333333333", trigger: "MANUAL", status: "SUCCEEDED", started_at: "2026-10-03T00:01:00Z", finished_at: "2026-10-03T00:01:01Z", execution_attempt: 1 };

async function expectRefreshSettled(page: Page) {
  // AntD's leaving spinner can remain in the accessible name after loading clears.
  // Verify the Product state, not the third-party motion node's removal timing.
  const refresh = page.getByRole("button", { name: /刷新執行紀錄$/ });
  await expect(refresh).toHaveCount(1);
  await expect(refresh).toBeVisible();
  await expect(refresh).toBeEnabled();
  await expect(refresh).not.toHaveClass(/ant-btn-loading/);
}

async function fixture(page: Page, existing = false, renewal = false) {
  let releaseRenewal!: () => void, renewedRead = false;
  const tokenGate = new Promise<void>(resolve => { releaseRenewal = resolve; });
  if (renewal) {
    await page.route("**/realms/aibox/.well-known/openid-configuration", route => route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: { issuer: "http://localhost:8081/realms/aibox", token_endpoint: "http://localhost:8081/realms/aibox/protocol/openid-connect/token", authorization_endpoint: "http://localhost:8081/realms/aibox/protocol/openid-connect/auth", userinfo_endpoint: "http://localhost:8081/realms/aibox/protocol/openid-connect/userinfo", jwks_uri: "http://localhost:8081/realms/aibox/protocol/openid-connect/certs" } }));
    await page.route("**/realms/aibox/protocol/openid-connect/userinfo", route => route.fulfill({ headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Authorization", "Access-Control-Allow-Methods": "GET" }, json: { sub: "reminder-member" } }));
    await page.route("**/realms/aibox/protocol/openid-connect/token", async route => {
      await tokenGate;
      await route.fulfill({ headers: { "Access-Control-Allow-Origin": "*" }, json: { access_token: "renewed-reminder-token", refresh_token: "synthetic-refresh-b", token_type: "Bearer", expires_in: 300, scope: "openid profile email" } });
    });
  }
  await page.addInitScript(({ renew }) => sessionStorage.setItem("oidc.user:http://localhost:8081/realms/aibox:ai-box-web", JSON.stringify({ access_token: "synthetic-reminder-browser-token", refresh_token: "synthetic-refresh-a", token_type: "Bearer", scope: "openid profile email", profile: { iss: "http://localhost:8081/realms/aibox", aud: "ai-box-web", sub: "reminder-member" }, expires_at: renew ? Math.floor(Date.now() / 1000) + 62 : 4102444800 })), { renew: renewal });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().headers().authorization === "Bearer renewed-reminder-token") renewedRead = true;
    let body: unknown = {};
    if (path.endsWith("/me")) body = { user_id: "u146", display_name: "一般員工", tenant_id: "t146", membership_id: "m146", membership_status: "ACTIVE", department_id: null, roles: ["MEMBER"], identity_provider: "KEYCLOAK", authentication_assurance: "STANDARD" };
    else if (path.endsWith("/tenant")) body = { tenant_id: "t146", name: "測試企業", status: "ACTIVE" };
    else if (path.endsWith("/version")) body = { app_name: "AI Box Gateway", version: "906-fixture", environment: "test", deployment_mode: "ON_SITE" };
    else if (path.endsWith("/health")) body = { status: "HEALTHY", checks: { database: true, keycloak: true } };
    else if (path.endsWith("/current")) body = { knowledge_base_id: "kb146", name: "測試文件", status: "ACTIVE" };
    else if (path.endsWith("/reminders")) body = existing ? [reminder] : [];
    else if (path.endsWith("/runs")) body = [scheduled];
    else if (path.includes("/identity-links/")) body = { linked: false };
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/");
  if (process.env.VITE_PUBLIC_DEMO_MODE === "true") await page.getByRole("menuitem", { name: /知識庫/ }).click();
  await expect(page.getByRole("heading", { name: "個人提醒", exact: true })).toBeVisible();
  // Finish the initial read before installing a delayed overlapping-read route.
  await expectRefreshSettled(page);
  return { releaseRenewal, wasRenewed: () => renewedRead };
}

test.use({ timezoneId: "America/Los_Angeles" });

test("refresh accessible name suffix is unique after loading settles", async ({ page }, testInfo) => {
  await fixture(page, true);
  const other = { ...reminder, reminder_id: "55555555-5555-4555-8555-555555555555", reminder_text: "第二張提醒" };
  await page.route("**/api/v1/reminders", route => route.fulfill({ json: [reminder, other] }));
  const card = page.locator(".ant-card").filter({ has: page.getByRole("heading", { name: "個人提醒", exact: true }) });
  const refresh = card.getByRole("button", { name: /刷新執行紀錄$/ });
  await expect(refresh).toHaveCount(1);
  const response = page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/reminders" && response.status() === 200);
  await refresh.click();
  await response;
  await expect(refresh).toBeEnabled();
  await expect(refresh).not.toHaveClass(/ant-btn-loading/);
  await expect(refresh).toHaveCount(1);
  await expect(card.getByRole("button", { name: /立即執行$/ })).toHaveCount(2);
  await expect(refresh.and(card.getByRole("button", { name: /立即執行$/ }))).toHaveCount(0);
  await expect(refresh.and(card.getByRole("button", { name: /建立提醒$/ }))).toHaveCount(0);
  const aria = await card.ariaSnapshot();
  const state = await refresh.evaluate(button => ({ text: button.textContent, spinner: Boolean(button.querySelector(".ant-btn-loading-icon")) }));
  await testInfo.attach("refresh-accessibility-contract", { body: JSON.stringify({ aria, state }), contentType: "application/json" });
});

test("successful collection refresh clears prior list read warning without mutation", async ({ page }) => {
  await fixture(page, true);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  let reads = 0, posts = 0;
  await page.route("**/api/v1/reminders", async route => {
    if (route.request().method() !== "GET") { posts++; await route.fallback(); return; }
    reads++;
    if (reads === 1) await route.fulfill({ status: 503, json: {} });
    else await route.fulfill({ json: [reminder] });
  });
  const refresh = page.getByRole("button", { name: /刷新執行紀錄$/ });
  const warning = page.getByText("無法取得提醒紀錄，請稍後刷新或重新登入。", { exact: true });
  await refresh.click();
  await expect(warning).toBeVisible();
  await expect(page.getByText(reminder.reminder_text, { exact: true })).toBeVisible();
  await refresh.click();
  await expect(warning).toHaveCount(0);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  expect(reads).toBe(2);
  expect(posts).toBe(0);
});

test("stale collection failure cannot restore warning after newer accepted list", async ({ page }) => {
  await fixture(page, true);
  let release!: () => void, started!: () => void, reads = 0, posts = 0;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const began = new Promise<void>(resolve => { started = resolve; });
  const newer = { ...reminder, reminder_text: "較新的提醒清單" };
  await page.route("**/api/v1/reminders", async route => {
    if (route.request().method() === "POST") { posts++; await route.fulfill({ status: 201, json: newer }); return; }
    if (++reads === 1) { started(); await gate; await route.fulfill({ status: 503, json: {} }); }
    else await route.fulfill({ json: [newer] });
  });
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await began;
  await page.getByLabel("提醒內容").fill(newer.reminder_text);
  await page.getByLabel("一次執行時間（台北）").fill("2099-11-01T09:30");
  await page.getByRole("button", { name: /建立提醒$/ }).click();
  await expect(page.getByText(newer.reminder_text, { exact: true })).toBeVisible();
  const finished = page.waitForResponse(response => response.url().endsWith("/api/v1/reminders") && response.status() === 503);
  release();
  await finished;
  await expect(page.getByText("無法取得提醒紀錄，請稍後刷新或重新登入。", { exact: true })).toHaveCount(0);
  await expect(page.getByText(newer.reminder_text, { exact: true })).toBeVisible();
  expect(reads).toBe(2);
  expect(posts).toBe(1);
});

test("successful explicit history refresh clears the prior read warning without mutation", async ({ page }) => {
  await fixture(page, true);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  let reads = 0;
  let writes = 0;
  await page.route("**/api/v1/reminders/**", async route => {
    if (route.request().method() !== "GET") writes++;
    if (new URL(route.request().url()).pathname.endsWith("/runs")) {
      reads++;
      if (reads === 1) await route.fulfill({ status: 503, json: {} });
      else await route.fulfill({ json: [scheduled] });
    } else await route.fallback();
  });
  const refresh = page.getByRole("button", { name: /刷新執行紀錄$/ });
  await refresh.click();
  const warning = page.getByText("部分執行紀錄無法取得，已保留先前紀錄，請稍後刷新。", { exact: true });
  await expect(warning).toBeVisible();
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  await refresh.click();
  await expect.poll(() => reads).toBe(2);
  expect(writes).toBe(0);
  await expect(warning).toHaveCount(0);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  expect(writes).toBe(0);
});

test("ordinary member creates once at Taipei time, independent of browser zone", async ({ page }) => {
  await fixture(page);
  let posts = 0;
  await page.route("**/api/v1/reminders", async route => {
    if (route.request().method() === "POST") {
      posts++;
      expect(route.request().postDataJSON()).toEqual({ reminder_text: "核對保固文件", timezone: "Asia/Taipei", scheduled_for: "2099-11-01T09:30:00+08:00" });
      await route.fulfill({ status: 201, json: reminder });
    } else await route.fulfill({ json: posts ? [reminder] : [] });
  });
  await page.getByLabel("提醒內容").fill(reminder.reminder_text);
  await page.getByLabel("一次執行時間（台北）").fill("2099-11-01T09:30");
  await page.getByRole("button", { name: "建立提醒", exact: true }).click();
  await expect(page.getByText(reminder.reminder_text, { exact: true })).toBeVisible();
  expect(posts).toBe(1);
  await expect(page.getByText("立即執行不會取消原定的一次提醒。", { exact: true })).toBeVisible();
});

test("read warning belongs to its reminder and another manual success cannot clear it", async ({ page }) => {
  await fixture(page, true);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  const other = { ...reminder, reminder_id: "55555555-5555-4555-8555-555555555555", reminder_text: "第二張提醒" };
  await page.route("**/api/v1/reminders", route => route.fulfill({ json: [reminder, other] }));
  let failFirst = true;
  await page.route("**/runs", async route => {
    const first = route.request().url().includes(reminder.reminder_id);
    if (first && failFirst) await route.fulfill({ status: 503, json: {} });
    else await route.fulfill({ json: [{ ...scheduled, reminder_id: first ? reminder.reminder_id : other.reminder_id }, { ...manual, reminder_id: first ? reminder.reminder_id : other.reminder_id }] });
  });
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  const first = page.getByRole("region", { name: reminder.reminder_text });
  const second = page.getByRole("region", { name: other.reminder_text });
  const warning = first.getByText("部分執行紀錄無法取得，已保留先前紀錄，請稍後刷新。", { exact: true });
  await expect(warning).toBeVisible();
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expectRefreshSettled(page);
  await expect(warning).toBeVisible();
  await page.route("**/run-now", route => route.fulfill({ json: { ...manual, reminder_id: other.reminder_id } }));
  await second.getByRole("button", { name: /立即執行$/ }).click();
  await expect(second.getByRole("button", { name: /立即執行$/ })).toBeEnabled();
  await expect(warning).toBeVisible();
  failFirst = false;
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expect(warning).toHaveCount(0);
});

test("stale failed history response cannot reintroduce a read warning after newer success", async ({ page }) => {
  await fixture(page, true);
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  let release!: () => void, started!: () => void, reads = 0;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const began = new Promise<void>(resolve => { started = resolve; });
  await page.route("**/runs", async route => {
    if (++reads === 1) { started(); await gate; await route.fulfill({ status: 503, json: {} }); }
    else await route.fulfill({ json: [scheduled, manual] });
  });
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await began;
  await page.route("**/run-now", route => route.fulfill({ json: manual }));
  await page.getByRole("button", { name: /立即執行$/ }).click();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  release();
  await expectRefreshSettled(page);
  await expect(page.getByText("部分執行紀錄無法取得，已保留先前紀錄，請稍後刷新。", { exact: true })).toHaveCount(0);
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
});

test("successful history read without durable run preserves uncertain manual warning", async ({ page }) => {
  await fixture(page, true);
  let posts = 0;
  await page.route("**/run-now", async route => { posts++; await route.abort("failed"); });
  await page.getByRole("button", { name: /立即執行$/ }).click();
  const warning = page.getByText("執行結果尚未確認，請刷新執行紀錄。", { exact: true });
  await expect(warning).toBeVisible();
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expectRefreshSettled(page);
  await expect(warning).toBeVisible();
  await expect(page.getByRole("button", { name: /立即執行$/ })).toBeDisabled();
  expect(posts).toBe(1);
});

test("422 displays safe validation and does not submit again", async ({ page }) => {
  await fixture(page);
  let posts = 0;
  await page.route("**/api/v1/reminders", async route => {
    if (route.request().method() === "POST") { posts++; await route.fulfill({ status: 422, json: { detail: [{ msg: "PRIVATE backend detail" }] } }); }
    else await route.fulfill({ json: [] });
  });
  await page.getByLabel("提醒內容").fill(reminder.reminder_text);
  await page.getByLabel("一次執行時間（台北）").fill("2099-11-01T09:30");
  await page.getByRole("button", { name: "建立提醒", exact: true }).click();
  await expect(page.getByText("請確認提醒內容與未來的台北時間，再自行送出。", { exact: true })).toBeVisible();
  await expect(page.getByText("PRIVATE backend detail")).toHaveCount(0);
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expectRefreshSettled(page);
  await expect(page.getByText("請確認提醒內容與未來的台北時間，再自行送出。", { exact: true })).toBeVisible();
  expect(posts).toBe(1);
});

test("Run Now locks pending, sends one UUID, retains scheduled run and reads durable history", async ({ page }) => {
  await fixture(page, true);
  let posts = 0, release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/run-now", async route => {
    posts++;
    expect(route.request().headers()["idempotency-key"]).toMatch(/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i);
    await gate;
    await route.fulfill({ json: manual });
  });
  await page.route("**/runs", async route => route.fulfill({ json: posts ? [scheduled, manual] : [scheduled] }));
  const button = page.getByRole("button", { name: /立即執行$/ });
  await button.click();
  await expect(button).toBeDisabled();
  expect(posts).toBe(1);
  release();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  await expect(page.getByText("立即執行紀錄", { exact: true })).toBeVisible();
  await expect(page.getByText(/LINE 已發送|通知已送達/)).toHaveCount(0);
});

test("ambiguous network does not resend; explicit refresh recovers same durable manual run", async ({ page }) => {
  await fixture(page, true);
  let posts = 0;
  const keys: string[] = [];
  await page.route("**/run-now", async route => {
    posts++; keys.push(route.request().headers()["idempotency-key"]);
    if (posts === 1) await route.abort("failed");
    else await route.fulfill({ json: manual });
  });
  await page.route("**/runs", async route => route.fulfill({ json: posts ? [scheduled, manual] : [scheduled] }));
  const button = page.getByRole("button", { name: /立即執行$/ });
  await button.click();
  await expect(page.getByText("執行結果尚未確認，請刷新執行紀錄。", { exact: true })).toBeVisible();
  await expect(button).toBeDisabled();
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  await expect(page.getByText("原定執行", { exact: true })).toBeVisible();
  await expect(page.getByText("執行結果尚未確認，請刷新執行紀錄。", { exact: true })).toBeVisible();
  expect(posts).toBe(1);
  await page.getByRole("button", { name: "以原識別碼確認執行", exact: true }).click();
  await expect(button).toBeEnabled();
  expect(posts).toBe(2);
  expect(keys[1]).toBe(keys[0]);
});

test("token renewal keeps a pending manual operation locked and does not erase an uncertain key", async ({ page }) => {
  const session = await fixture(page, true, true);
  let release!: () => void, posts = 0;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/run-now", async route => { posts++; await gate; await route.abort("failed"); });
  const button = page.getByRole("button", { name: /立即執行$/ });
  await button.click();
  session.releaseRenewal();
  await expect.poll(session.wasRenewed).toBe(true);
  await expect(button).toBeDisabled();
  release();
  await expect(page.getByText("執行結果尚未確認，請刷新執行紀錄。", { exact: true })).toBeVisible();
  await expect(button).toBeDisabled();
  expect(posts).toBe(1);
});

test("token renewal preserves a creating request and completion unlocks its form", async ({ page }) => {
  const session = await fixture(page, false, true);
  let release!: () => void, posts = 0;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/v1/reminders", async route => {
    if (route.request().method() === "POST") { posts++; await gate; await route.fulfill({ status: 201, json: reminder }); }
    else await route.fulfill({ json: [] });
  });
  await page.getByLabel("提醒內容").fill(reminder.reminder_text);
  await page.getByLabel("一次執行時間（台北）").fill("2099-11-01T09:30");
  await page.getByRole("button", { name: "建立提醒", exact: true }).click();
  session.releaseRenewal();
  await expect.poll(session.wasRenewed).toBe(true);
  await expect(page.getByLabel("提醒內容")).toHaveValue(reminder.reminder_text);
  release();
  await expect(page.getByLabel("提醒內容")).toBeEnabled();
  expect(posts).toBe(1);
});

test("older overlapping history read cannot overwrite a newer manual result", async ({ page }) => {
  await fixture(page, true);
  let reads = 0, release!: () => void, manualDone = false;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/runs", async route => {
    reads++;
    if (reads === 1) { await gate; await route.fulfill({ json: [scheduled] }); }
    else await route.fulfill({ json: manualDone ? [scheduled, manual] : [scheduled] });
  });
  await page.route("**/run-now", async route => { manualDone = true; await route.fulfill({ json: manual }); });
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expect.poll(() => reads).toBe(1);
  await page.getByRole("button", { name: /立即執行$/ }).click();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  release();
  await expect(page.getByRole("button", { name: /刷新執行紀錄$/ })).toBeEnabled();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
});

test("older manual history response cannot overwrite a newer whole-card refresh", async ({ page }) => {
  await fixture(page, true);
  let reads = 0, release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/runs", async route => {
    reads++;
    if (reads === 1) { await gate; await route.fulfill({ json: [scheduled, { ...manual, status: "PENDING" }] }); }
    else await route.fulfill({ json: [scheduled, manual] });
  });
  await page.route("**/run-now", async route => route.fulfill({ json: manual }));
  await page.getByRole("button", { name: /立即執行$/ }).click();
  await expect.poll(() => reads).toBe(1);
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  release();
  await expect(page.getByRole("button", { name: /立即執行$/ })).toBeEnabled();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
});

test("new explicit Run Now uses a new key and failed history remains distinct", async ({ page }) => {
  await fixture(page, true);
  const keys: string[] = [];
  const failed = { ...manual, run_id: "44444444-4444-4444-8444-444444444444", status: "FAILED", error_code: "OWNER_INACTIVE" };
  await page.route("**/run-now", async route => { keys.push(route.request().headers()["idempotency-key"]); await route.fulfill({ json: keys.length === 1 ? manual : failed }); });
  await page.route("**/runs", async route => route.fulfill({ json: keys.length > 1 ? [scheduled, manual, failed] : [scheduled, manual] }));
  const button = page.getByRole("button", { name: /立即執行$/ });
  await button.click();
  await expect(button).toBeEnabled();
  await button.click();
  await expect(page.getByText("執行失敗", { exact: true })).toBeVisible();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[1]).not.toBe(keys[0]);
});

test("inactive membership does not expose Reminder card", async ({ page }) => {
  await fixture(page, true);
  await page.route("**/api/v1/me", route => route.fulfill({ json: { user_id: "u146", display_name: "一般員工", tenant_id: "t146", membership_id: "m146", membership_status: "DISABLED", department_id: null, roles: ["MEMBER"], identity_provider: "KEYCLOAK", authentication_assurance: "STANDARD" } }));
  await page.getByRole("button", { name: process.env.VITE_PUBLIC_DEMO_MODE === "true" ? /重新整理工作空間$/ : /重新整理$/ }).first().click();
  await expect(page.getByRole("heading", { name: "個人提醒", exact: true })).toHaveCount(0);
});

test("two reminders keep independent manual histories when reads overlap", async ({ page }) => {
  await fixture(page, true);
  const other = { ...reminder, reminder_id: "55555555-5555-4555-8555-555555555555", reminder_text: "第二張提醒" };
  await page.route("**/api/v1/reminders", route => route.fulfill({ json: [reminder, other] }));
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  const first = page.getByRole("region", { name: reminder.reminder_text });
  const second = page.getByRole("region", { name: other.reminder_text });
  await expect(second).toBeVisible();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/run-now", route => route.fulfill({ json: { ...manual, reminder_id: route.request().url().includes(other.reminder_id) ? other.reminder_id : reminder.reminder_id } }));
  await page.route("**/runs", async route => {
    if (route.request().url().includes(reminder.reminder_id)) await gate;
    const id = route.request().url().includes(other.reminder_id) ? other.reminder_id : reminder.reminder_id;
    await route.fulfill({ json: [{ ...scheduled, reminder_id: id }, { ...manual, reminder_id: id }] });
  });
  await first.getByRole("button", { name: /立即執行$/ }).click();
  await second.getByRole("button", { name: /立即執行$/ }).click();
  await expect(second.getByText("執行完成", { exact: true })).toBeVisible();
  release();
  await expect(first.getByText("執行完成", { exact: true })).toBeVisible();
});

test("delayed list refresh does not overwrite a newer manual history", async ({ page }) => {
  await fixture(page, true);
  let release!: () => void, listStarted!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const started = new Promise<void>(resolve => { listStarted = resolve; });
  await page.route("**/api/v1/reminders", async route => { listStarted(); await gate; await route.fulfill({ json: [reminder] }); });
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  await started;
  await page.route("**/run-now", route => route.fulfill({ json: manual }));
  let reads = 0;
  await page.route("**/runs", route => route.fulfill({ json: ++reads === 1 ? [scheduled, manual] : [scheduled] }));
  await page.getByRole("button", { name: /立即執行$/ }).click();
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  release();
  await expectRefreshSettled(page);
  await expect(page.getByText("執行完成", { exact: true })).toBeVisible();
  expect(reads).toBe(1);
});

test("identity switch unmounts old pending write and never shows old member result", async ({ page }) => {
  await fixture(page, true);
  await page.route("**/api/v1/reminders", route => route.fulfill({ status: 503, json: {} }));
  await page.getByRole("button", { name: /刷新執行紀錄$/ }).click();
  const listWarning = page.getByText("無法取得提醒紀錄，請稍後刷新或重新登入。", { exact: true });
  await expect(listWarning).toBeVisible();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/run-now", async route => { await gate; await route.fulfill({ json: manual }); });
  await page.getByRole("button", { name: /立即執行$/ }).click();
  await page.route("**/api/v1/me", route => route.fulfill({ json: { user_id: "other-user", display_name: "另一員工", tenant_id: "t146", membership_id: "other-membership", membership_status: "ACTIVE", department_id: null, roles: ["MEMBER"], identity_provider: "KEYCLOAK", authentication_assurance: "STANDARD" } }));
  await page.route("**/api/v1/reminders", route => route.fulfill({ json: [] }));
  await page.getByRole("button", { name: process.env.VITE_PUBLIC_DEMO_MODE === "true" ? /重新整理工作空間$/ : /重新整理$/ }).first().click();
  await expect(page.getByText("尚無個人提醒", { exact: true })).toBeVisible();
  await expect(listWarning).toHaveCount(0);
  release();
  await expect(page.getByText("執行完成", { exact: true })).toHaveCount(0);
  await expect(page.getByText(reminder.reminder_text, { exact: true })).toHaveCount(0);
});
