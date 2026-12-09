import { expect, test, type Page } from "@playwright/test";

const AUTHORITY = "http://localhost:8081/realms/aibox";
const AUTHORIZATION_PATH = `${AUTHORITY}/protocol/openid-connect/auth`;
const TOKEN_PATH = `${AUTHORITY}/protocol/openid-connect/token`;
const USERINFO_PATH = `${AUTHORITY}/protocol/openid-connect/userinfo`;
const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";

function encodeJwtPart(value: unknown): string {
  return btoa(JSON.stringify(value))
    .replace(/=+$/u, "")
    .replace(/\+/gu, "-")
    .replace(/\//gu, "_");
}

function idToken(): string {
  return [
    encodeJwtPart({ alg: "RS256", typ: "JWT" }),
    encodeJwtPart({
      iss: AUTHORITY,
      aud: "ai-box-web",
      sub: "renewal-user",
      preferred_username: "renewal-user",
      iat: Math.floor(Date.now() / 1_000),
      exp: Math.floor(Date.now() / 1_000) + 3_600,
    }),
    "test-signature",
  ].join(".");
}

function deferred() {
  let resolve: () => void = () => undefined;
  const promise = new Promise<void>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

async function mockProductIdentity(page: Page, bearerTokens: string[]) {
  for (const path of ["/api/v1/me", "/api/v1/tenant", "/api/v1/knowledge-bases/current"]) {
    await page.route(`**${path}`, async (route) => {
      bearerTokens.push(route.request().headers().authorization ?? "");
      const body = path.endsWith("/me")
        ? {
            user_id: "00000000-0000-0000-0000-000000000004",
            display_name: "Renewal User",
            tenant_id: "00000000-0000-0000-0000-000000000001",
            membership_id: "00000000-0000-0000-0000-000000000005",
            membership_status: "ACTIVE",
            department_id: null,
            roles: ["KNOWLEDGE_READER"],
            identity_provider: "KEYCLOAK",
            authentication_assurance: "STANDARD",
          }
        : path.endsWith("/tenant")
          ? {
              tenant_id: "00000000-0000-0000-0000-000000000001",
              name: "Renewal Enterprise",
              status: "ACTIVE",
            }
          : {
              knowledge_base_id: "00000000-0000-0000-0000-000000000010",
              name: "Enterprise Knowledge",
              status: "ACTIVE",
            };
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    });
  }
}

test("real oidc-client refresh grant preserves the in-progress Manual Upload UI and switches bearer", async ({ page }) => {
  const refreshGate = deferred();
  const bearerTokens: string[] = [];
  const pollingBearerTokens: string[] = [];
  const tokenBodies: URLSearchParams[] = [];
  let authorizationCount = 0;
  await mockProductIdentity(page, bearerTokens);
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", async (route) => {
    bearerTokens.push(route.request().headers().authorization ?? "");
    await route.fulfill({
      status: 201,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        uploaded_file_id: "00000000-0000-0000-0000-000000000022",
        original_filename: "renewal.pdf",
        mime_type: "application/pdf",
        size_bytes: 10,
        sha256: "a".repeat(64),
        status: "PROCESSING",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", async (route) => {
    const authorization = route.request().headers().authorization ?? "";
    pollingBearerTokens.push(authorization);
    const renewed = authorization === "Bearer access-b";
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        version_number: 1,
        title: "續期期間保留的文件",
        status: renewed ? "READY" : "PROCESSING",
        is_active: renewed,
        created_at: "2030-01-02T03:04:05Z",
        active_from: renewed ? "2030-01-02T03:04:06Z" : null,
        failure_category: null,
        message: renewed ? "Ready" : "Processing",
      }),
    });
  });

  const corsHeaders = {
    "Access-Control-Allow-Origin": "*",
    "Cache-Control": "no-store",
  };
  await page.route(`${AUTHORITY}/.well-known/openid-configuration`, (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    headers: corsHeaders,
    body: JSON.stringify({
      issuer: AUTHORITY,
      authorization_endpoint: AUTHORIZATION_PATH,
      token_endpoint: TOKEN_PATH,
      userinfo_endpoint: USERINFO_PATH,
      jwks_uri: `${AUTHORITY}/protocol/openid-connect/certs`,
    }),
  }));
  await page.route(`${AUTHORIZATION_PATH}**`, async (route) => {
    authorizationCount += 1;
    const requestUrl = new URL(route.request().url());
    expect(requestUrl.searchParams.get("response_type")).toBe("code");
    expect(requestUrl.searchParams.get("code_challenge_method")).toBe("S256");
    expect(requestUrl.searchParams.get("scope")).toBe("openid profile email");
    const callback = new URL(requestUrl.searchParams.get("redirect_uri")!);
    callback.searchParams.set("code", "renewal-code");
    callback.searchParams.set("state", requestUrl.searchParams.get("state")!);
    await route.fulfill({ status: 302, headers: { Location: callback.href }, body: "" });
  });
  await page.route(TOKEN_PATH, async (route) => {
    const body = new URLSearchParams(route.request().postData() ?? "");
    tokenBodies.push(body);
    if (body.get("grant_type") === "refresh_token") {
      await refreshGate.promise;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: corsHeaders,
        body: JSON.stringify({
          access_token: "access-b",
          refresh_token: "synthetic-refresh-b",
          token_type: "Bearer",
          expires_in: 300,
          scope: "openid profile email",
        }),
      });
      return;
    }
    expect(body.get("grant_type")).toBe("authorization_code");
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({
        access_token: "access-a",
        refresh_token: "synthetic-refresh-a",
        token_type: "Bearer",
        expires_in: 63,
        scope: "openid profile email",
        id_token: idToken(),
      }),
    });
  });
  await page.route(USERINFO_PATH, async (route) => {
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({
        status: 204,
        headers: {
          ...corsHeaders,
          "Access-Control-Allow-Headers": "Authorization",
          "Access-Control-Allow-Methods": "GET",
        },
        body: "",
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({ sub: "renewal-user", preferred_username: "renewal-user" }),
    });
  });

  await page.goto("/");
  await page.getByRole("button", { name: "公司帳號登入" }).first().click();
  if (publicDemoMode) {
    await page.getByRole("menuitem", { name: "知識庫" }).click();
    await expect.poll(() => new URL(page.url()).pathname).toBe("/");
  }
  await expect(page.getByText("Manual Upload Hero Demo", { exact: true })).toBeVisible();
  await page.getByLabel("文件標題").fill("續期期間保留的輸入");
  await page.getByLabel("上傳文件").setInputFiles({
    name: "renewal.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("renewal-pdf"),
  });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect.poll(() => pollingBearerTokens.includes("Bearer access-a")).toBe(true);
  await expect(page.getByText("renewal.pdf", { exact: true })).toBeVisible();

  await expect.poll(() => tokenBodies.filter((body) => body.get("grant_type") === "refresh_token").length, {
    timeout: 10_000,
  }).toBe(1);
  await expect(page.getByText("正在延續登入狀態", { exact: true })).toBeVisible();
  await expect(page.getByText("renewal.pdf", { exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/$/u);
  expect(authorizationCount).toBe(1);
  expect(await page.locator("iframe").count()).toBe(0);

  refreshGate.resolve();
  await expect(page.getByText("正在延續登入狀態", { exact: true })).toHaveCount(0);
  if (!publicDemoMode) {
    await expect(page.getByText("VALID", { exact: true })).toBeVisible();
  }
  await expect(page.getByText("文件已完成索引、授權檢索與 Citation Mapping 驗證。", { exact: true })).toBeVisible();
  expect(pollingBearerTokens).toContain("Bearer access-b");
  await expect.poll(() => bearerTokens.filter((value) => value === "Bearer access-b").length).toBeGreaterThan(0);

  const refreshBody = tokenBodies.find((body) => body.get("grant_type") === "refresh_token")!;
  expect(refreshBody.get("client_id")).toBe("ai-box-web");
  expect(refreshBody.has("refresh_token")).toBe(true);
  expect(refreshBody.has("client_secret")).toBe(false);
  expect(authorizationCount).toBe(1);
  expect(await page.locator("body").innerText()).not.toContain("synthetic-refresh");
  expect(await page.evaluate(() => JSON.stringify(window.localStorage))).not.toContain("synthetic-refresh");
});

test("an expiring session without a refresh token asks for reauthentication without iframe fallback", async ({ page }) => {
  const bearerTokens: string[] = [];
  await mockProductIdentity(page, bearerTokens);
  await page.addInitScript(({ authority }) => {
    window.sessionStorage.setItem(
      `oidc.user:${authority}:ai-box-web`,
      JSON.stringify({
        access_token: "access-without-refresh",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: authority,
          aud: "ai-box-web",
          sub: "renewal-user",
          preferred_username: "renewal-user",
        },
        expires_at: Math.floor(Date.now() / 1_000) + 61,
      }),
    );
  }, { authority: AUTHORITY });

  await page.goto("/");

  if (publicDemoMode) {
    await expect(page.getByText("需要重新登入", { exact: true })).toBeVisible({ timeout: 5_000 });
    await expect(page.locator(".aibox-workspace-shell")).toBeVisible();
  } else {
    await expect(page.getByText("自動續期失敗", { exact: true })).toBeVisible({ timeout: 5_000 });
    await expect(page.getByText("Manual Upload Hero Demo", { exact: true })).toBeVisible();
  }
  await expect(page.getByRole("button", { name: "重新登入" })).toBeVisible();
  expect(await page.locator("iframe").count()).toBe(0);
});
