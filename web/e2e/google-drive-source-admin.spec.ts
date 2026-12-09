import { expect, test, type Page } from "@playwright/test";

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";

async function seedOidcSession(page: Page) {
  const authority = process.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
  const oidcStorageKey = `oidc.user:${authority}:ai-box-web`;
  await page.addInitScript(
    ({ storageKey, issuer }) => {
      window.sessionStorage.setItem(storageKey, JSON.stringify({
        access_token: "test-access-token",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: issuer,
          aud: "ai-box-web",
          sub: "demo-admin-subject",
          preferred_username: "demo-admin",
        },
        expires_at: 4_102_444_800,
      }));
    },
    { storageKey: oidcStorageKey, issuer: authority },
  );
}

async function mockIdentity(page: Page, roles: string[]) {
  await page.route("**/api/v1/me", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      user_id: "00000000-0000-0000-0000-000000000004",
      display_name: "Public Demo User",
      tenant_id: "00000000-0000-0000-0000-000000000001",
      membership_id: "00000000-0000-0000-0000-000000000005",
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
    body: JSON.stringify({
      tenant_id: "00000000-0000-0000-0000-000000000001",
      name: "Public Demo Enterprise",
      status: "ACTIVE",
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/current", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      name: "Enterprise Knowledge",
      status: "ACTIVE",
    }),
  }));
  await page.route("**/api/v1/identity/line-link", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ linked: false }),
  }));
}

async function openGoogleDriveWorkspace(page: Page) {
  await page.goto("/");
  await page.getByRole("menuitem", { name: "Google Drive" }).click();
  await expect.poll(() => new URL(page.url()).pathname).toBe("/");
}

test("Tenant Admin sees safe status and sync succeeds only after generation advances", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let generation = 4;
  let syncRequests = 0;
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      source_id: "11111111-1111-4111-8111-111111111111",
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: "demo-folder-1",
      credential_configured: true,
      sync_status: "HEALTHY",
      freshness_status: "CURRENT",
      sync_generation: generation,
      last_successful_sync_at: "2026-09-11T01:02:03Z",
      last_error_code: null,
    }),
  }));
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", async (route) => {
    syncRequests += 1;
    generation = 5;
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({ status: "QUEUED" }),
    });
  });

  await openGoogleDriveWorkspace(page);
  await expect(page.getByRole("heading", { name: "Google Drive", exact: true })).toBeVisible();
  await expect(page.getByText("4", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toBeVisible();
  await expect(page.getByText("5", { exact: true })).toBeVisible();
  expect(syncRequests).toBe(1);
  expect(await page.content()).not.toContain("credential_ref");
});

test("non-admin never renders Google Drive controls", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["MEMBER"]);

  let requested = false;
  await page.route("**/api/v1/knowledge-sources/google-drive/**", async (route) => {
    requested = true;
    await route.fulfill({ status: 500, body: "must not be called" });
  });
  await page.goto("/");

  await expect(page.getByRole("complementary", { name: "工作空間資訊" })).toBeVisible();
  await expect(page.getByText("目前使用者：Public Demo User", { exact: true })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "Google Drive" })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Google Drive", exact: true })).toHaveCount(0);
  expect(requested).toBe(false);
});

test("reauthorization-required state disables sync without sending a request", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let syncRequested = false;
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      source_id: "11111111-1111-4111-8111-111111111111",
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: "demo-folder-1",
      credential_configured: true,
      sync_status: "AUTH_REQUIRED",
      freshness_status: "STALE",
      sync_generation: 4,
      last_successful_sync_at: null,
      last_error_code: "OAUTH_REFRESH_REVOKED",
    }),
  }));
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", async (route) => {
    syncRequested = true;
    await route.fulfill({ status: 500, body: "must not be called" });
  });

  await openGoogleDriveWorkspace(page);
  await expect(page.getByText("AUTH_REQUIRED", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "同步一次" })).toBeDisabled();
  expect(syncRequested).toBe(false);
});

test("Tenant Admin starts first Google consent with only the selected folder", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: false,
      source_id: null,
      knowledge_base_id: null,
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: null,
      credential_configured: false,
      sync_status: "NOT_CONFIGURED",
      freshness_status: "UNKNOWN",
      sync_generation: 0,
      last_successful_sync_at: null,
      last_error_code: null,
    }),
  }));
  let startBody: unknown = null;
  let startAuthorization: string | undefined;
  await page.route("**/api/v1/knowledge-sources/google-drive/oauth/start", async (route) => {
    startBody = route.request().postDataJSON();
    startAuthorization = route.request().headers().authorization;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ authorization_url: "https://accounts.google.com/google-consent-fixture" }),
    });
  });
  await page.route("https://accounts.google.com/**", (route) => route.fulfill({
    status: 200,
    contentType: "text/html",
    body: "<h1>Google consent fixture</h1>",
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByLabel("Google Drive 資料夾 ID").fill("demo-folder-1");
  await page.getByRole("button", { name: "連結 Google Drive" }).click();
  await expect(page.getByRole("heading", { name: "Google consent fixture" })).toBeVisible();
  expect(startAuthorization).toBe("Bearer test-access-token");
  expect(startBody).toEqual({ selected_folder_id: "demo-folder-1" });
});

test("AUTH_REQUIRED starts reauthorization without Product selectors", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      source_id: "11111111-1111-4111-8111-111111111111",
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: "server-folder",
      credential_configured: false,
      sync_status: "AUTH_REQUIRED",
      freshness_status: "STALE",
      sync_generation: 5,
      last_successful_sync_at: null,
      last_error_code: "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED",
    }),
  }));
  let startBody: unknown = null;
  await page.route("**/api/v1/knowledge-sources/google-drive/oauth/start", async (route) => {
    startBody = route.request().postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ authorization_url: "https://accounts.google.com/google-consent-fixture" }),
    });
  });
  await page.route("https://accounts.google.com/**", (route) => route.fulfill({
    status: 200,
    contentType: "text/html",
    body: "<h1>Google consent fixture</h1>",
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByRole("button", { name: "重新授權 Google Drive" }).click();
  await expect(page.getByRole("heading", { name: "Google consent fixture" })).toBeVisible();
  expect(startBody).toEqual({});
});

test("OAuth result finalizes with current Bearer and an empty body", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  let finalized = 0;
  let finalizeBody: string | null = "not-called";
  let finalizeAuthorization: string | undefined;
  await page.route("**/api/v1/knowledge-sources/google-drive/oauth/finalize", async (route) => {
    finalized += 1;
    finalizeBody = route.request().postData();
    finalizeAuthorization = route.request().headers().authorization;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        configured: true,
        source_id: "11111111-1111-4111-8111-111111111111",
        knowledge_base_id: "00000000-0000-0000-0000-000000000010",
        source_type: "GOOGLE_DRIVE",
        source_name: "Google Drive",
        selected_folder_id: "demo-folder-1",
        credential_configured: true,
        sync_status: "NEVER_SYNCED",
        freshness_status: "UNKNOWN",
        sync_generation: 0,
        last_successful_sync_at: null,
        last_error_code: null,
      }),
    });
  });
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      source_id: "11111111-1111-4111-8111-111111111111",
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: "demo-folder-1",
      credential_configured: true,
      sync_status: "NEVER_SYNCED",
      freshness_status: "UNKNOWN",
      sync_generation: 0,
      last_successful_sync_at: null,
      last_error_code: null,
    }),
  }));

  await page.goto("/google-drive/oauth/result");
  await expect(page.getByText("Google Drive 授權已完成", { exact: true })).toBeVisible();
  await expect.poll(() => new URL(page.url()).pathname).toBe("/");
  expect(finalized).toBe(1);
  expect(finalizeAuthorization).toBe("Bearer test-access-token");
  expect(finalizeBody).toBeNull();
});

test("retry waits through unchanged baseline degradation and then accepts a new healthy generation", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let statusRequests = 0;
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => {
    statusRequests += 1;
    const completed = statusRequests >= 4;
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        configured: true,
        source_id: "11111111-1111-4111-8111-111111111111",
        knowledge_base_id: "00000000-0000-0000-0000-000000000010",
        source_type: "GOOGLE_DRIVE",
        source_name: "Google Drive",
        selected_folder_id: "demo-folder-1",
        credential_configured: true,
        sync_status: completed ? "HEALTHY" : "DEGRADED",
        freshness_status: completed ? "CURRENT" : "STALE",
        sync_generation: completed ? 5 : 4,
        last_successful_sync_at: completed ? "2026-09-11T01:02:03Z" : null,
        last_error_code: completed ? null : "PROVIDER_UNAVAILABLE",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", (route) => route.fulfill({
    status: 202,
    contentType: "application/json",
    body: JSON.stringify({ status: "QUEUED" }),
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toBeVisible();
  await expect(page.getByText("5", { exact: true })).toBeVisible();
});

test("confirmed delete keeps polling through cleanup pending until healthy", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let statusRequests = 0;
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => {
    statusRequests += 1;
    const baseline = statusRequests === 1;
    const completed = statusRequests >= 4;
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        configured: true,
        source_id: "11111111-1111-4111-8111-111111111111",
        knowledge_base_id: "00000000-0000-0000-0000-000000000010",
        source_type: "GOOGLE_DRIVE",
        source_name: "Google Drive",
        selected_folder_id: "demo-folder-1",
        credential_configured: true,
        sync_status: baseline || completed ? "HEALTHY" : "DEGRADED",
        freshness_status: baseline || completed ? "CURRENT" : "STALE",
        sync_generation: baseline ? 4 : 5,
        last_successful_sync_at: baseline || completed ? "2026-09-11T01:02:03Z" : null,
        last_error_code: baseline || completed ? null : "GOOGLE_DRIVE:DELETE_PENDING",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", (route) => route.fulfill({
    status: 202,
    contentType: "application/json",
    body: JSON.stringify({ status: "QUEUED" }),
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toBeVisible();
  await expect(page.getByText("5", { exact: true })).toBeVisible();
});

test("polling deadline never turns an unchanged generation into success", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await page.addInitScript(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = ((handler: TimerHandler, timeout?: number, ...args: unknown[]) => (
      nativeSetTimeout(handler, Math.min(timeout ?? 0, 1), ...args)
    )) as typeof window.setTimeout;
  });
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      source_id: "11111111-1111-4111-8111-111111111111",
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      source_type: "GOOGLE_DRIVE",
      source_name: "Google Drive",
      selected_folder_id: "demo-folder-1",
      credential_configured: true,
      sync_status: "HEALTHY",
      freshness_status: "CURRENT",
      sync_generation: 4,
      last_successful_sync_at: "2026-09-11T01:02:03Z",
      last_error_code: null,
    }),
  }));
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", (route) => route.fulfill({
    status: 202,
    contentType: "application/json",
    body: JSON.stringify({ status: "QUEUED" }),
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByText("尚未確認同步完成，請重新整理狀態。", { exact: true })).toBeVisible();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toHaveCount(0);
});

test("a new degradation after a healthy baseline is a terminal safe failure", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  let statusRequests = 0;
  await page.route("**/api/v1/knowledge-sources/google-drive/status", (route) => {
    statusRequests += 1;
    const failed = statusRequests >= 2;
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        configured: true,
        source_id: "11111111-1111-4111-8111-111111111111",
        knowledge_base_id: "00000000-0000-0000-0000-000000000010",
        source_type: "GOOGLE_DRIVE",
        source_name: "Google Drive",
        selected_folder_id: "demo-folder-1",
        credential_configured: true,
        sync_status: failed ? "DEGRADED" : "HEALTHY",
        freshness_status: failed ? "STALE" : "CURRENT",
        sync_generation: 4,
        last_successful_sync_at: "2026-09-11T01:02:03Z",
        last_error_code: failed ? "PROVIDER_UNAVAILABLE" : null,
      }),
    });
  });
  await page.route("**/api/v1/knowledge-sources/google-drive/sync", (route) => route.fulfill({
    status: 202,
    contentType: "application/json",
    body: JSON.stringify({ status: "QUEUED" }),
  }));

  await openGoogleDriveWorkspace(page);
  await page.getByRole("button", { name: "同步一次" }).click();
  await expect(page.getByRole("alert").getByText("PROVIDER_UNAVAILABLE", { exact: true })).toBeVisible();
  await expect(page.getByText("同步完成，知識來源已更新", { exact: true })).toHaveCount(0);
});
