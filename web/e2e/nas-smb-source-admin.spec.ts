import { expect, test, type Page } from "@playwright/test";

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";
const TENANT_ID = "00000000-0000-4000-8000-000000000001";
const MEMBERSHIP_ID = "00000000-0000-4000-8000-000000000002";
const KNOWLEDGE_BASE_ID = "00000000-0000-4000-8000-000000000003";
const SOURCE_ID = "00000000-0000-4000-8000-000000000004";

async function seedOidcSession(page: Page) {
  await page.addInitScript(() => {
    window.sessionStorage.setItem(
      "oidc.user:http://localhost:8081/realms/aibox:ai-box-web",
      JSON.stringify({
        access_token: "nas-admin-token",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: "http://localhost:8081/realms/aibox",
          aud: "ai-box-web",
          sub: "nas-admin-subject",
          preferred_username: "nas-admin",
        },
        expires_at: 4_102_444_800,
      }),
    );
  });
}

async function mockIdentity(page: Page, roles: string[]) {
  await page.route("**/api/v1/me", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      user_id: "00000000-0000-4000-8000-000000000005",
      display_name: "NAS 管理員",
      tenant_id: TENANT_ID,
      membership_id: MEMBERSHIP_ID,
      membership_status: "ACTIVE",
      department_id: null,
      roles,
      identity_provider: "KEYCLOAK",
      authentication_assurance: "STANDARD",
    }),
  }));
  await page.route("**/api/v1/tenant", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ tenant_id: TENANT_ID, name: "NAS Demo Tenant", status: "ACTIVE" }),
  }));
  await page.route("**/api/v1/knowledge-bases/current", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      knowledge_base_id: KNOWLEDGE_BASE_ID,
      name: "企業知識庫",
      status: "ACTIVE",
    }),
  }));
  await page.route("**/api/v1/capabilities/line-account-link", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ enabled: false }),
  }));
  await page.route("**/api/v1/identity/line-link", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ linked: false }),
  }));
}

function sourceStatus(overrides: Record<string, unknown> = {}) {
  return {
    configured: false,
    source_id: null,
    knowledge_base_id: null,
    source_type: "NAS_SMB",
    source_name: "NAS / SMB",
    credential_configured: false,
    sync_status: "NOT_CONFIGURED",
    freshness_status: "UNKNOWN",
    sync_generation: 0,
    last_successful_sync_at: null,
    last_error_code: null,
    ...overrides,
  };
}

test("NAS data-area policy saves draft, explicitly replaces legacy ACL and stops queries", async ({ page }) => {
  test.skip(!publicDemoMode, "Public workspace capability test requires demo mode");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify(sourceStatus({
      configured: true, source_id: SOURCE_ID, credential_configured: true, sync_status: "HEALTHY",
    })),
  }));
  let policy = { source_id: SOURCE_ID, expected_version: 0, effective: null as Record<string, unknown> | null,
    draft: null as Record<string, unknown> | null, legacy_unclassified_grant_count: 1,
    requires_legacy_resolution: true, catalog_truncated: false,
    catalog: [{ subject_type: "MEMBERSHIP", subject_id: MEMBERSHIP_ID, display_name: "允許使用者" }] };
  const mutations: Array<{ method: string; path: string; payload: Record<string, unknown> }> = [];
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb/acl-policy**", async route => {
    const method = route.request().method();
    const path = new URL(route.request().url()).pathname;
    if (method !== "GET") {
      const payload = route.request().postDataJSON();
      mutations.push({ method, path, payload });
      if (method === "PUT") {
        policy = { ...policy, expected_version: 1, draft: { policy_id: SOURCE_ID, policy_version: 1,
          status: "DRAFT", subjects: payload.subjects } };
      } else if (path.endsWith("/activate")) {
        policy = { ...policy, draft: null, requires_legacy_resolution: false,
          legacy_unclassified_grant_count: 0, effective: { ...policy.draft, status: "ACTIVE" } };
      } else {
        policy = { ...policy, effective: { ...policy.effective, status: "REVOKED" } };
      }
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(policy) });
  });
  await page.goto("/");
  await page.getByRole("menuitem", { name: "NAS / SMB" }).click();
  await expect(page.getByText("資料區存取", { exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "可存取對象" }).click();
  await page.getByText("允許使用者", { exact: false }).last().click();
  await page.getByRole("button", { name: "儲存存取草稿" }).click();
  await expect(page.getByText("草稿尚未生效", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "啟用存取政策" })).toBeDisabled();
  await page.getByRole("checkbox", { name: "我確認以資料區政策取代此來源全部現有文件權限" }).check();
  await page.getByRole("button", { name: "啟用存取政策" }).click();
  await expect(page.getByText("存取政策已啟用", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "停止此資料區查詢" }).click();
  await expect(page.getByText("已停止此資料區查詢", { exact: true })).toBeVisible();
  expect(mutations).toEqual([
    { method: "PUT", path: "/api/v1/admin/knowledge-sources/nas-smb/acl-policy",
      payload: { expected_version: 0, subjects: [{ subject_type: "MEMBERSHIP", subject_id: MEMBERSHIP_ID }] } },
    { method: "POST", path: "/api/v1/admin/knowledge-sources/nas-smb/acl-policy/activate",
      payload: { expected_version: 1, legacy_resolution: "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS" } },
    { method: "POST", path: "/api/v1/admin/knowledge-sources/nas-smb/acl-policy/revoke", payload: { expected_version: 1 } },
  ]);
});

test("PM79 NAS activate requests fresh login once and reload retains draft without auto-activation", async ({ page }) => {
  test.skip(!publicDemoMode, "Public workspace capability test requires demo mode");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify(sourceStatus({ configured: true, source_id: SOURCE_ID })),
  }));
  const policy = {
    source_id: SOURCE_ID, expected_version: 7, effective: null,
    draft: { policy_id: SOURCE_ID, policy_version: 7, status: "DRAFT",
      subjects: [{ subject_type: "MEMBERSHIP", subject_id: MEMBERSHIP_ID }] },
    catalog: [{ subject_type: "MEMBERSHIP", subject_id: MEMBERSHIP_ID, display_name: "允許使用者" }],
    catalog_truncated: false, legacy_unclassified_grant_count: 0, requires_legacy_resolution: false,
  };
  let activations = 0;
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb/acl-policy**", async route => {
    if (route.request().method() === "POST") {
      activations += 1;
      expect(route.request().postDataJSON().expected_version).toBe(7);
      await route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({
        detail: { code: "SOURCE_ACL_POLICY_REAUTH_REQUIRED", message: "請重新登入公司帳號，再確認啟用此存取草稿。" },
      }) });
    } else {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(policy) });
    }
  });
  const authority = "http://localhost:8081/realms/aibox";
  const authorizationPath = `${authority}/protocol/openid-connect/auth`;
  const authorizations: URL[] = [];
  await page.route(`${authority}/.well-known/openid-configuration`, route => route.fulfill({
    status: 200, contentType: "application/json", headers: { "Access-Control-Allow-Origin": "*" },
    body: JSON.stringify({ issuer: authority, authorization_endpoint: authorizationPath,
      token_endpoint: `${authority}/protocol/openid-connect/token`,
      userinfo_endpoint: `${authority}/protocol/openid-connect/userinfo`, jwks_uri: `${authority}/protocol/openid-connect/certs` }),
  }));
  await page.route(`${authorizationPath}**`, route => {
    authorizations.push(new URL(route.request().url()));
    return route.fulfill({ status: 200, contentType: "text/html", body: "<main>Company login</main>" });
  });
  await page.goto("/");
  await page.getByRole("menuitem", { name: "NAS / SMB" }).click();
  await expect(page.getByRole("button", { name: "啟用存取政策" })).toBeEnabled();
  await page.getByRole("button", { name: "啟用存取政策" }).click();
  await expect.poll(() => authorizations.length).toBe(1);
  expect(authorizations[0].searchParams.get("prompt")).toBe("login");
  expect(activations).toBe(1);
  // Independently simulate the normal authenticated App reload after callback.
  await page.goto("/");
  await page.getByRole("menuitem", { name: "NAS / SMB" }).click();
  await expect(page.getByText("草稿尚未生效", { exact: true })).toBeVisible();
  await expect(page.locator(".ant-select-selection-item")).toContainText("允許使用者");
  await expect(page.getByRole("button", { name: "啟用存取政策" })).toBeEnabled();
  expect(activations).toBe(1);
});

test("NAS policy version conflict stays visible without auto-retry; explicit refresh reads the new version", async ({ page }) => {
  test.skip(!publicDemoMode, "Public workspace capability test requires demo mode");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify(sourceStatus({ configured: true, source_id: SOURCE_ID })),
  }));
  let reads = 0;
  const versions: number[] = [];
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb/acl-policy", async route => {
    if (route.request().method() === "PUT") {
      versions.push(route.request().postDataJSON().expected_version);
      await route.fulfill({ status: 409, contentType: "application/json",
        body: JSON.stringify({ detail: { code: "SOURCE_ACL_POLICY_VERSION_CONFLICT", message: "資料區政策已變更，請重新讀取後再操作。" } }) });
      return;
    }
    reads += 1;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      source_id: SOURCE_ID, expected_version: reads === 1 ? 0 : 4,
      effective: null, draft: null, catalog: [], catalog_truncated: false,
      legacy_unclassified_grant_count: 0, requires_legacy_resolution: false,
    }) });
  });
  await page.goto("/");
  await page.getByRole("menuitem", { name: "NAS / SMB" }).click();
  await page.getByRole("button", { name: "儲存存取草稿" }).click();
  await expect(page.getByText("資料區政策操作未完成", { exact: true })).toBeVisible();
  expect(versions).toEqual([0]);
  expect(reads).toBe(1);
  await page.getByRole("button", { name: "重新讀取存取政策" }).click();
  await expect(page.getByText("資料區政策操作未完成", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "儲存存取草稿" }).click();
  await expect(page.getByText("資料區政策操作未完成", { exact: true })).toBeVisible();
  expect(versions).toEqual([0, 4]);
});

test("Tenant Admin configures and syncs the bounded NAS source from AI Box", async ({ page }) => {
  test.skip(!publicDemoMode, "Public workspace capability test requires demo mode");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let status = sourceStatus();
  let passwordPayload: Record<string, unknown> | null = null;
  let syncRequests = 0;
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb", async (route) => {
    if (route.request().method() === "POST") {
      passwordPayload = route.request().postDataJSON() as Record<string, unknown>;
      status = sourceStatus({
        configured: true,
        source_id: SOURCE_ID,
        knowledge_base_id: KNOWLEDGE_BASE_ID,
        credential_configured: true,
        sync_status: "NEVER_SYNCED",
      });
    }
    await route.fulfill({ status: route.request().method() === "POST" ? 201 : 200, contentType: "application/json", body: JSON.stringify(status) });
  });
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb/sync", async (route) => {
    syncRequests += 1;
    status = sourceStatus({
      configured: true,
      source_id: SOURCE_ID,
      knowledge_base_id: KNOWLEDGE_BASE_ID,
      credential_configured: true,
      sync_status: "HEALTHY",
      freshness_status: "CURRENT",
      sync_generation: 1,
      last_successful_sync_at: "2026-09-13T08:00:00Z",
    });
    await route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify({ status: "QUEUED" }) });
  });

  await page.goto("/");
  await page.getByRole("menuitem", { name: "NAS / SMB" }).click();
  await expect(page.getByRole("heading", { name: "NAS / SMB 資料來源" })).toBeVisible();
  await expect(page.getByText("未設定", { exact: true }).first()).toBeVisible();

  const password = page.getByLabel("NAS / SMB 密碼");
  await password.fill("fixture-password-never-render-back");
  await page.getByRole("button", { name: "儲存設定" }).click();

  expect(passwordPayload).toEqual({
    knowledge_base_id: KNOWLEDGE_BASE_ID,
    password: "fixture-password-never-render-back",
  });
  await expect(page.getByLabel("NAS / SMB 密碼")).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("fixture-password-never-render-back");
  await expect(page.getByText("已安全保存", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toBeVisible();
  await expect(page.getByText("最新", { exact: true })).toBeVisible();
  await expect(page.getByText("正常", { exact: true })).toBeVisible();
  expect(syncRequests).toBe(1);

  const body = await page.locator("body").innerText();
  for (const forbidden of [
    "127.0.0.1",
    "14445",
    "aibox-demo-nas",
    "aiboxnasfixture",
    "credential_ref",
    "SecretStore",
    "systemd",
    "PgQueuer",
    "Dify",
    "mount options",
    "sync_generation",
    "last_error_code",
  ]) {
    expect(body).not.toContain(forbidden);
  }
});

test("non-admin cannot discover NAS navigation and backend denial remains authoritative", async ({ page }) => {
  test.skip(!publicDemoMode, "Public workspace capability test requires demo mode");
  await seedOidcSession(page);
  await mockIdentity(page, ["MEMBER"]);
  await page.route("**/api/v1/admin/knowledge-sources/nas-smb/sync", (route) => route.fulfill({
    status: 403,
    contentType: "application/json",
    body: JSON.stringify({ detail: { code: "NAS_SMB_SOURCE_ADMIN_REQUIRED", message: "權限不足" } }),
  }));

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "NAS / SMB" })).toHaveCount(0);
  const result = await page.evaluate(async () => {
    const response = await fetch("/api/v1/admin/knowledge-sources/nas-smb/sync", {
      method: "POST",
      headers: { Authorization: "Bearer nas-admin-token" },
    });
    return response.status;
  });
  expect(result).toBe(403);
});
