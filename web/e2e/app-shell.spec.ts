import { expect, test, type Page } from "@playwright/test";

const BOOTSTRAP_REQUIRED_DETAIL =
  "Deployment is not bootstrapped; authenticated identity may perform one-time bootstrap";
const UNLINKED_IDENTITY_DETAIL = "Authenticated identity is not linked to an AI Box user";
const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";

async function mockRuntimeStatus(
  page: Page,
  deploymentMode: "CUSTOMER_OWNED_CLOUD_PRIVATE" | "ON_SITE" = "CUSTOMER_OWNED_CLOUD_PRIVATE",
) {
  await page.route("**/api/v1/health", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "HEALTHY",
        checks: {
          database: true,
          keycloak: true,
        },
      }),
    });
  });

  await page.route("**/api/v1/runtime/health", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "HEALTHY",
        checks: { dify: true },
      }),
    });
  });

  await page.route("**/api/v1/version", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        app_name: "AI Box Gateway",
        version: "0.1.0",
        environment: "test",
        deployment_mode: deploymentMode,
      }),
    });
  });
}

async function seedOidcSession(page: Page, accessToken = "test-access-token") {
  const oidcStorageKey = "oidc.user:http://localhost:8081/realms/aibox:ai-box-web";
  await page.addInitScript(
    ({ storageKey, storedUser }) => {
      window.sessionStorage.setItem(storageKey, storedUser);
    },
    {
      storageKey: oidcStorageKey,
      storedUser: JSON.stringify({
        access_token: accessToken,
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: "http://localhost:8081/realms/aibox",
          aud: "ai-box-web",
          sub: "bootstrap-admin-subject",
          preferred_username: "bootstrap-admin",
        },
        expires_at: 4_102_444_800,
      }),
    },
  );
}

test("unauthenticated app shell exposes login entry and runtime status", async ({ page }) => {
  test.skip(publicDemoMode, "Internal app-shell behavior is covered without public demo mode");
  await mockRuntimeStatus(page);

  await page.goto("/");

  await expect(page.getByRole("heading", { name: "AI Box", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "公司帳號登入" }).first()).toBeVisible();
  await expect(page.getByText("登入 AI Box", { exact: true })).toBeVisible();
  await expect(page.getByText("AI Box Core Health", { exact: true })).toBeVisible();
  await expect(page.getByText("database: OK", { exact: true })).toBeVisible();
  await expect(page.getByText("AI / Automation Runtime", { exact: true })).toBeVisible();
  await expect(page.getByText("dify: OK", { exact: true })).toBeVisible();
  await expect(page.getByText("AI Box Gateway", { exact: true })).toBeVisible();
  await expect(page.getByText("Customer-owned Cloud Private", { exact: true })).toBeVisible();
});

test("failed status refresh clears stale healthy and version data", async ({ page }) => {
  test.skip(publicDemoMode, "Internal app-shell behavior is covered without public demo mode");
  let failHealth = false;

  await page.route("**/api/v1/health", async (route) => {
    if (failHealth) {
      await route.fulfill({ status: 502, contentType: "text/plain", body: "upstream unavailable" });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "HEALTHY", checks: { database: true } }),
    });
  });
  await page.route("**/api/v1/runtime/health", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "HEALTHY", checks: { dify: true } }),
    });
  });
  await page.route("**/api/v1/version", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        app_name: "AI Box Gateway",
        version: "0.1.0",
        environment: "test",
        deployment_mode: "CUSTOMER_OWNED_CLOUD_PRIVATE",
      }),
    });
  });

  await page.goto("/");
  await expect(page.getByText("database: OK", { exact: true })).toBeVisible();
  await expect(page.getByText("AI Box Gateway", { exact: true })).toBeVisible();

  failHealth = true;
  await page.getByRole("button", { name: "重新整理" }).click();

  await expect(page.getByText("系統狀態讀取失敗", { exact: true })).toBeVisible();
  await expect(page.getByText("database: OK", { exact: true })).toHaveCount(0);
  await expect(page.getByText("AI Box Gateway", { exact: true })).toHaveCount(0);
  await expect(page.getByText("尚未取得 Health 資訊", { exact: true })).toBeVisible();
});

test("authenticated first-run identity waits for automatic operator provisioning without browser secrets", async ({ page }) => {
  test.skip(publicDemoMode, "Enrollment UI is intentionally absent from the public demo bundle");
  await seedOidcSession(page);
  await mockRuntimeStatus(page, "ON_SITE");

  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 403,
      contentType: "application/json",
      body: JSON.stringify({ detail: BOOTSTRAP_REQUIRED_DETAIL }),
    });
  });
  await page.route("**/api/v1/tenant", async (route) => {
    await route.fulfill({
      status: 403,
      contentType: "application/json",
      body: JSON.stringify({ detail: BOOTSTRAP_REQUIRED_DETAIL }),
    });
  });

  await page.goto("/");

  await expect(page.getByText("部署初始化尚未完成", { exact: true })).toBeVisible();
  await expect(page.getByText(
    "部署程序會自動建立 Tenant 與首位管理員，不需要在瀏覽器輸入部署密鑰。請稍後重新整理；若狀態持續不變，請檢查部署紀錄。",
    { exact: true },
  )).toBeVisible();
  await expect(page.getByLabel("Bootstrap Token")).toHaveCount(0);
  await expect(page.getByLabel("Tenant 名稱")).toHaveCount(0);
  await expect(page.getByLabel("管理員顯示名稱")).toHaveCount(0);
});

test("authenticated unlinked identity on initialized deployment never sees bootstrap entry", async ({ page }) => {
  test.skip(publicDemoMode, "Enrollment UI is intentionally absent from the public demo bundle");
  await seedOidcSession(page);
  await mockRuntimeStatus(page, "CUSTOMER_OWNED_CLOUD_PRIVATE");

  const unlinkedBody = JSON.stringify({ detail: UNLINKED_IDENTITY_DETAIL });
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({ status: 403, contentType: "application/json", body: unlinkedBody });
  });
  await page.route("**/api/v1/tenant", async (route) => {
    await route.fulfill({ status: 403, contentType: "application/json", body: unlinkedBody });
  });

  await page.goto("/");

  await expect(page.getByText(UNLINKED_IDENTITY_DETAIL, { exact: true })).toBeVisible();
  await expect(page.getByText("首次 Tenant Bootstrap", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Bootstrap Token")).toHaveCount(0);
});

test("authenticated unlinked identity claims the one-time tenant admin invitation without persisting its token", async ({ page }) => {
  test.skip(publicDemoMode, "Enrollment UI is intentionally absent from the public demo bundle");
  const accessToken = "test-access-token";
  const invitationId = "11111111-1111-4111-8111-111111111111";
  const claimToken = "tenant-admin-claim-token-that-must-never-persist";
  await seedOidcSession(page, accessToken);
  await mockRuntimeStatus(page, "CUSTOMER_OWNED_CLOUD_PRIVATE");

  let enrolled = false;
  await page.route("**/api/v1/me", async (route) => {
    if (!enrolled) {
      await route.fulfill({
        status: 403,
        contentType: "application/json",
        body: JSON.stringify({ detail: UNLINKED_IDENTITY_DETAIL }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "Human Tenant Admin",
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
    if (!enrolled) {
      await route.fulfill({
        status: 403,
        contentType: "application/json",
        body: JSON.stringify({ detail: UNLINKED_IDENTITY_DETAIL }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        tenant_id: "00000000-0000-0000-0000-000000000001",
        name: "Example Enterprise",
        status: "ACTIVE",
      }),
    });
  });

  let requestHeaders: Record<string, string> | null = null;
  let requestBody: Record<string, string> | null = null;
  let releaseClaimResponse: (() => void) | null = null;
  const responseGate = new Promise<void>((resolve) => {
    releaseClaimResponse = resolve;
  });
  await page.route("**/api/v1/identity/tenant-admin-enrollment/claim", async (route) => {
    requestHeaders = await route.request().allHeaders();
    requestBody = route.request().postDataJSON() as Record<string, string>;
    await responseGate;
    enrolled = true;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ENROLLED" }),
    });
  });

  await page.goto("/");

  await expect(page.getByText("完成 Tenant Admin Enrollment", { exact: true })).toBeVisible();
  await expect(page.getByText("首次 Tenant Bootstrap", { exact: true })).toHaveCount(0);
  await page.getByLabel("Invitation ID").fill(invitationId);
  await page.getByLabel("Claim Token").fill(claimToken);
  await page.getByRole("button", { name: "完成管理員認領" }).click();

  await expect.poll(() => requestHeaders?.authorization ?? null).toBe(`Bearer ${accessToken}`);
  await expect(page.getByLabel("Claim Token")).toHaveValue("");
  expect(requestBody).toEqual({
    invitation_id: invitationId,
    claim_token: claimToken,
  });
  const persistedWhilePending = await page.evaluate(() => JSON.stringify({
    local: Object.entries(window.localStorage),
    session: Object.entries(window.sessionStorage),
  }));
  expect(persistedWhilePending).not.toContain(claimToken);

  releaseClaimResponse?.();
  await expect(page.getByText("AI Box Identity Context", { exact: true })).toBeVisible();
  await expect(page.getByText("完成 Tenant Admin Enrollment", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Human Tenant Admin", { exact: true })).toBeVisible();
});

test("tenant admin manages model provider without API key readback or persistence", async ({ page }) => {
  test.skip(publicDemoMode, "Model Provider administration is intentionally absent from the public demo bundle");
  const accessToken = "test-access-token";
  const providerKey = "provider-secret-that-must-never-persist";
  await seedOidcSession(page, accessToken);
  await mockRuntimeStatus(page);
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "Tenant Admin",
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
        name: "Example Enterprise",
        status: "ACTIVE",
      }),
    });
  });

  let providerConfigured = false;
  let submittedBody: Record<string, unknown> | null = null;
  let releaseUpdate: (() => void) | null = null;
  const updateGate = new Promise<void>((resolve) => {
    releaseUpdate = resolve;
  });
  await page.route("**/api/v1/admin/model-provider", async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          provider: "OPENAI_COMPATIBLE",
          configured: providerConfigured,
          base_url: providerConfigured ? "https://model.example.invalid/v1" : null,
          model_name: providerConfigured ? "ai-box" : null,
          endpoint_model_name: providerConfigured ? "auto/best-chat" : null,
          context_size: providerConfigured ? 200000 : null,
          max_output_tokens: providerConfigured ? 4096 : null,
          api_key_configured: providerConfigured,
          pending_change: false,
          runtime_status: providerConfigured ? "VALID" : "UNVERIFIED",
          last_operation: providerConfigured ? "APPLY" : null,
          last_error_code: null,
          last_validated_at: providerConfigured ? "2030-01-02T03:04:05Z" : null,
        }),
      });
      return;
    }
    submittedBody = route.request().postDataJSON() as Record<string, unknown>;
    await updateGate;
    providerConfigured = true;
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        status: "QUEUED",
        operation_id: "11111111-1111-4111-8111-111111111111",
      }),
    });
  });

  await page.goto("/");

  await expect(page.getByText("模型 Provider", { exact: true })).toBeVisible();
  await expect(page.getByText("API Key 尚未設定", { exact: true })).toBeVisible();
  await page.getByLabel("Base URL").fill("https://model.example.invalid/v1");
  await page.getByLabel("模型名稱", { exact: true }).fill("ai-box");
  await page.getByLabel("上游模型名稱").fill("auto/best-chat");
  await page.getByLabel("Context Size").fill("200000");
  await page.getByLabel("Max Output Tokens").fill("4096");
  await page.getByLabel("API Key").fill(providerKey);
  await page.getByRole("button", { name: "儲存並套用" }).click();

  await expect.poll(() => submittedBody?.api_key ?? null).toBe(providerKey);
  await expect.poll(() => submittedBody?.endpoint_model_name ?? null).toBe("auto/best-chat");
  await expect(page.getByLabel("API Key")).toHaveValue("");
  releaseUpdate?.();
  await expect(page.getByText("設定已排入處理", { exact: true })).toBeVisible();
  await expect(page.getByLabel("模型名稱", { exact: true })).toBeDisabled();
  await expect(page.getByLabel("上游模型名稱")).toBeEditable();
  const persisted = await page.evaluate(() => JSON.stringify({
    local: Object.entries(window.localStorage),
    session: Object.entries(window.sessionStorage),
  }));
  expect(persisted).not.toContain(providerKey);
});

test("non-admin never renders model provider controls", async ({ page }) => {
  test.skip(publicDemoMode, "Internal role UI is covered without public demo mode");
  await seedOidcSession(page);
  await mockRuntimeStatus(page);
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "Member",
        tenant_id: "00000000-0000-0000-0000-000000000001",
        membership_id: "00000000-0000-0000-0000-000000000005",
        membership_status: "ACTIVE",
        department_id: null,
        roles: ["MEMBER"],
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
        name: "Example Enterprise",
        status: "ACTIVE",
      }),
    });
  });

  await page.goto("/");

  await expect(page.getByText("AI Box Identity Context", { exact: true })).toBeVisible();
  await expect(page.getByText("模型 Provider", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("API Key")).toHaveCount(0);
});

test("public demo mode keeps authenticated tenant context without operational or secret surfaces", async ({ page }) => {
  test.skip(!publicDemoMode, "Public demo bundle behavior requires VITE_PUBLIC_DEMO_MODE=true");
  await seedOidcSession(page);

  const forbiddenRequests: string[] = [];
  for (const path of [
    "/api/v1/health",
    "/api/v1/runtime/health",
    "/api/v1/version",
    "/api/v1/admin/model-provider",
  ]) {
    await page.route(`**${path}*`, async (route) => {
      forbiddenRequests.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
      await route.fulfill({ status: 500, body: "public demo must not request this route" });
    });
  }
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "Public Demo Admin",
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
        name: "Public Demo Enterprise",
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
        name: "Enterprise Knowledge",
        status: "ACTIVE",
      }),
    });
  });
  await page.route("**/api/v1/chat/query", async (route) => {
    expect(route.request().method()).toBe("POST");
    expect(route.request().postDataJSON()).toEqual({
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      question: "公司的資料保存原則是什麼？",
    });
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        conversation_id: "00000000-0000-0000-0000-000000000020",
        message_id: "00000000-0000-0000-0000-000000000021",
        answer_status: "ANSWERED",
        content: "客戶私有資料只保留在客戶控制的儲存位置。",
        trace_id: "public-workspace-trace",
        citations: [
          {
            citation_id: "00000000-0000-0000-0000-000000000022",
            ordinal: 1,
            document_id: "00000000-0000-0000-0000-000000000023",
            document_version_id: "00000000-0000-0000-0000-000000000024",
            source_id: null,
            locator: { kind: "pdf", page: 3 },
            display_snapshot: { document_title: "資料治理政策.pdf", document_version_number: 2 },
            source_snapshot: {},
          },
          {
            citation_id: "00000000-0000-0000-0000-000000000025",
            ordinal: 2,
            document_id: "00000000-0000-0000-0000-000000000023",
            document_version_id: "00000000-0000-0000-0000-000000000024",
            source_id: null,
            locator: { page: 3, kind: "pdf" },
            display_snapshot: { document_title: "資料治理政策.pdf", document_version_number: 2 },
            source_snapshot: {},
          },
        ],
      }),
    });
  });

  await page.goto("/");

  await expect(page.locator(".aibox-workspace-shell")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "AI Box 工作台" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "你好，Public Demo Admin" })).toBeVisible();
  await expect(page.getByText("Public Demo Enterprise", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("Public Demo Admin", { exact: true })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "首頁" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "知識庫" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "Google Drive" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "NAS / SMB" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "首頁" }).locator('[aria-current="page"]')).toHaveCount(1);
  await expect(page.getByRole("menuitem", { name: "知識庫" }).locator('[aria-current="page"]')).toHaveCount(0);
  await expect(page.getByRole("heading", { level: 1, name: "你好，Public Demo Admin" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 2, name: "快捷功能" })).toBeVisible();
  await expect(page.getByText("Manual Upload Hero Demo", { exact: true })).toHaveCount(0);

  await page.getByLabel("向企業知識提問").fill("公司的資料保存原則是什麼？");
  await page.getByRole("button", { name: "詢問 AI Box" }).click();
  await expect(page.getByText("客戶私有資料只保留在客戶控制的儲存位置。", { exact: true })).toBeVisible();
  await expect(page.locator(".aibox-workspace-citations > span")).toHaveText([
    "[E1]、[E2] · 資料治理政策.pdf · 文件版本 2 · 第 3 頁",
  ]);

  await page.getByRole("menuitem", { name: "知識庫" }).click();
  await expect(page).toHaveURL("http://127.0.0.1:4173/");
  await expect(page.getByRole("menuitem", { name: "首頁" }).locator('[aria-current="page"]')).toHaveCount(0);
  await expect(page.getByRole("menuitem", { name: "知識庫" }).locator('[aria-current="page"]')).toHaveCount(1);
  await expect(page.getByText("Manual Upload Hero Demo", { exact: true })).toBeVisible();

  for (const hidden of [
    "LINE",
    "排程任務",
    "系統狀態",
    "最近對話",
    "應用市場",
  ]) {
    await expect(page.getByText(hidden, { exact: true })).toHaveCount(0);
  }
  await expect(page.getByText("AI Box Core Health", { exact: true })).toHaveCount(0);
  await expect(page.getByText("AI / Automation Runtime", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Version", { exact: true })).toHaveCount(0);
  await expect(page.getByText("模型 Provider", { exact: true })).toHaveCount(0);
  await expect(page.getByText("完成 Tenant Admin Enrollment", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("API Key")).toHaveCount(0);
  await expect(page.getByLabel("Claim Token")).toHaveCount(0);
  expect(forbiddenRequests).toEqual([]);
});
