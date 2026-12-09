import { expect, test, type Page, type Request, type Route } from "@playwright/test";

declare const process: { env: Record<string, string | undefined> };

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";
const FLOW_ID = "A1234567890_B123456789";
const SECOND_FLOW_ID = "B1234567890_A123456789";
const HANDOFF = `lalh1.v1.${"A".repeat(16)}.${"A".repeat(22)}`;
const V2_HANDOFF = `lalh2.v1.${"A".repeat(16)}.${"A".repeat(22)}`;
const SECOND_HANDOFF = `lalh1.v1.${"B".repeat(16)}.${"B".repeat(21)}A`;
const FLOW_STORAGE_KEY = "aibox.line-account-link.flow.v1";
const FLOW_PROTOCOL_STORAGE_KEY = "aibox.line-account-link.protocol.v1";
const FLOW_READBACK_STORAGE_KEY = "aibox.line-account-link.readback.v1";
const FLOW_MARKER = "line-account-link-v1";
const OIDC_AUTHORITY = "http://localhost:8081/realms/aibox";
const OIDC_STORAGE_KEY = `oidc.user:${OIDC_AUTHORITY}:ai-box-web`;
const OIDC_AUTHORIZATION_PATH = `${OIDC_AUTHORITY}/protocol/openid-connect/auth`;
const OIDC_TOKEN_PATH = `${OIDC_AUTHORITY}/protocol/openid-connect/token`;
const OIDC_USERINFO_PATH = `${OIDC_AUTHORITY}/protocol/openid-connect/userinfo`;
const HANDOFF_PATH = "/api/v1/integrations/line/account-links/handoff";
const CONFIRM_PATH = "/api/v1/integrations/line/account-links/confirm";
const REDIRECT_PATH = "/api/v1/integrations/line/account-links/redirect";
const CADDY_CALLBACK_CANARY = "aibox-callback-log-canary-7d6f5e";

type OidcMockOptions = {
  readonly response?: "success" | "error";
  readonly includeIssuer?: boolean;
  readonly sessionState?: string;
  readonly tokenGate?: Promise<void>;
  readonly failToken?: boolean;
};

type OidcObservation = {
  authorizationUrl: string;
  authorizationCookie: string;
  callbackUrl: string;
  tokenCount: number;
  tokenBody: string;
  tokenPageHref: string;
  tokenHistoryHref: string;
  userInfoCount: number;
};

function encodeJwtPart(value: unknown): string {
  return btoa(JSON.stringify(value))
    .replace(/=+$/u, "")
    .replace(/\+/gu, "-")
    .replace(/\//gu, "_");
}

function testIdToken(): string {
  return [
    encodeJwtPart({ alg: "RS256", typ: "JWT" }),
    encodeJwtPart({
      iss: OIDC_AUTHORITY,
      aud: "ai-box-web",
      sub: "line-link-subject",
      preferred_username: "line-link-user",
      iat: 1_893_456_000,
      exp: 4_102_444_800,
    }),
    "test-signature",
  ].join(".");
}

async function installOidcMock(
  page: Page,
  options: OidcMockOptions = {},
): Promise<OidcObservation> {
  const observation: OidcObservation = {
    authorizationUrl: "",
    authorizationCookie: "",
    callbackUrl: "",
    tokenCount: 0,
    tokenBody: "",
    tokenPageHref: "",
    tokenHistoryHref: "",
    userInfoCount: 0,
  };
  const corsHeaders = {
    "Access-Control-Allow-Origin": "*",
    "Cache-Control": "no-store",
  };

  await page.route(`${OIDC_AUTHORITY}/.well-known/openid-configuration`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({
        issuer: OIDC_AUTHORITY,
        authorization_endpoint: OIDC_AUTHORIZATION_PATH,
        token_endpoint: OIDC_TOKEN_PATH,
        userinfo_endpoint: OIDC_USERINFO_PATH,
        jwks_uri: `${OIDC_AUTHORITY}/protocol/openid-connect/certs`,
      }),
    });
  });
  await page.route(`${OIDC_AUTHORIZATION_PATH}**`, async (route) => {
    const authorization = new URL(route.request().url());
    observation.authorizationUrl = authorization.href;
    observation.authorizationCookie = route.request().headers().cookie ?? "";
    expect(authorization.searchParams.get("client_id")).toBe("ai-box-web");
    expect(authorization.searchParams.get("response_type")).toBe("code");
    expect(authorization.searchParams.get("code_challenge_method")).toBe("S256");
    expect(authorization.searchParams.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/u);
    expect(authorization.searchParams.get("scope")?.split(" ")).toEqual([
      "openid",
      "profile",
      "email",
    ]);

    const state = authorization.searchParams.get("state");
    const redirectUri = authorization.searchParams.get("redirect_uri");
    expect(state).toMatch(/^[A-Za-z0-9]+$/u);
    expect(redirectUri).not.toBeNull();
    const callback = new URL(redirectUri!);
    if ((options.response ?? "success") === "success") {
      callback.searchParams.set("code", "callback-query-canary-code");
    } else {
      callback.searchParams.set("error", "access_denied");
      callback.searchParams.set("error_description", "使用者取消登入");
    }
    callback.searchParams.set("state", state!);
    if (options.sessionState !== undefined) {
      callback.searchParams.set("session_state", options.sessionState);
    }
    if (options.includeIssuer) {
      callback.searchParams.set("iss", OIDC_AUTHORITY);
    }
    observation.callbackUrl = callback.href;
    await route.fulfill({
      status: 302,
      headers: { Location: callback.href, "Cache-Control": "no-store" },
      body: "",
    });
  });
  await page.route(OIDC_TOKEN_PATH, async (route) => {
    observation.tokenCount += 1;
    observation.tokenBody = route.request().postData() ?? "";
    observation.tokenPageHref = page.url();
    observation.tokenHistoryHref = await page.evaluate(() => window.location.href);
    await options.tokenGate;
    if (options.failToken) {
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        headers: corsHeaders,
        body: JSON.stringify({ error: "temporarily_unavailable" }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({
        access_token: "oidc-access-token",
        token_type: "Bearer",
        expires_in: 300,
        scope: "openid profile email",
        id_token: testIdToken(),
      }),
    });
  });
  await page.route(OIDC_USERINFO_PATH, async (route) => {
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
    observation.userInfoCount += 1;
    expect(route.request().headers().authorization).toBe("Bearer oidc-access-token");
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({
        sub: "line-link-subject",
        preferred_username: "line-link-user",
      }),
    });
  });
  return observation;
}

async function captureSessionStorageWrites(
  page: Page,
): Promise<Array<{ key: string; value: string }>> {
  const writes: Array<{ key: string; value: string }> = [];
  await page.exposeFunction(
    "__aiboxCaptureSessionStorageWrite",
    (key: string, value: string) => writes.push({ key, value }),
  );
  await page.addInitScript(() => {
    const originalSetItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function setItem(key: string, value: string): void {
      originalSetItem.call(this, key, value);
      if (this === window.sessionStorage) {
        const capture = (
          globalThis as unknown as {
            __aiboxCaptureSessionStorageWrite: (capturedKey: string, capturedValue: string) => Promise<void>;
          }
        ).__aiboxCaptureSessionStorageWrite;
        void capture(key, value);
      }
    };
  });
  return writes;
}

function flowCookieName(flowId: string): string {
  return `aibox-line-handoff-test-v1-${flowId}`;
}

function flowCookie(flowId: string, maxAge = 300): string {
  return `${flowCookieName(flowId)}=opaque-browser-envelope-${flowId}; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=${maxAge}`;
}

function v2FlowCookieName(flowId: string, redirect = false): string {
  return `aibox-line-${redirect ? "redirect" : "handoff"}-test-v2-${flowId}`;
}

function v2FlowCookie(flowId: string): string {
  return `${v2FlowCookieName(flowId)}=lalb2.v1.iv.opaque-browser-envelope; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=3600`;
}

function v2Inspection(
  status: "READY" | "ISSUING" | "WAITING_LINE" | "COMPLETED" | "CANCELLED" | "EXPIRED" | "PROVIDER_REJECTED" | "UNKNOWN" | "UNAVAILABLE",
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  const deadline = "2030-01-02T04:04:05.654321Z";
  const defaults: Record<string, Record<string, unknown>> = {
    READY: { deadline_kind: "HUMAN", expires_at: deadline, can_confirm: true, can_cancel: true, can_redirect: false },
    ISSUING: { deadline_kind: "RESULT_ACCESS", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    WAITING_LINE: { deadline_kind: "PROVIDER_COMPLETION", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    COMPLETED: { deadline_kind: "RESULT_ACCESS", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    CANCELLED: { deadline_kind: "RESULT_ACCESS", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    EXPIRED: { deadline_kind: "HUMAN", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    PROVIDER_REJECTED: { deadline_kind: "RESULT_ACCESS", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    UNKNOWN: { deadline_kind: "RESULT_ACCESS", expires_at: deadline, can_confirm: false, can_cancel: false, can_redirect: false },
    UNAVAILABLE: { deadline_kind: "NONE", expires_at: null, can_confirm: false, can_cancel: false, can_redirect: false },
  };
  return {
    version: "V2",
    status,
    server_time: "2030-01-02T03:04:05.654321Z",
    ...defaults[status],
    ...overrides,
  };
}

async function seedV2Flow(page: Page, accessToken = "line-flow-access-token"): Promise<void> {
  await seedOidcSession(page, accessToken);
  await page.context().addCookies([{
    name: v2FlowCookieName(FLOW_ID),
    value: "lalb2.v1.iv.opaque-browser-envelope",
    domain: "127.0.0.1",
    path: "/api/v1/integrations/line/account-links",
    httpOnly: true,
    sameSite: "Strict",
    secure: false,
  }]);
  await page.addInitScript(
    ({ flowKey, protocolKey, flowId }) => {
      window.sessionStorage.setItem(flowKey, flowId);
      window.sessionStorage.setItem(protocolKey, "V2");
    },
    { flowKey: FLOW_STORAGE_KEY, protocolKey: FLOW_PROTOCOL_STORAGE_KEY, flowId: FLOW_ID },
  );
}

async function seedOidcSession(page: Page, accessToken = "line-flow-access-token") {
  await page.addInitScript(
    ({ storageKey, storedUser }) => {
      window.sessionStorage.setItem(storageKey, storedUser);
    },
    {
      storageKey: OIDC_STORAGE_KEY,
      storedUser: JSON.stringify({
        access_token: accessToken,
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: OIDC_AUTHORITY,
          aud: "ai-box-web",
          sub: "line-link-subject",
          preferred_username: "line-link-user",
        },
        expires_at: 4_102_444_800,
      }),
    },
  );
}

async function fulfillBootstrapOrInspect(route: Route) {
  if (route.request().method() === "POST") {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
    });
    return;
  }
  await route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }),
  });
}

test("V3 logged-in entry automatically completes once with named receipt and no LINE redirect", async ({ page }) => {
  await seedOidcSession(page);
  let confirms = 0;
  let legacyReads = 0;
  let redirects = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() !== "POST") legacyReads += 1;
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }) });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirms += 1;
    expect(route.request().method()).toBe("POST");
    expect(route.request().headers().authorization).toBe("Bearer line-flow-access-token");
    expect(route.request().headers()["x-aibox-link-flow"]).toBe(FLOW_ID);
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ version: "V3", status: "COMPLETED", account_display_name: "allow-user" }) });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirects += 1;
    await route.abort();
  });
  await page.goto(`/line/account-link#handoff=lald3.v1.${"A".repeat(16)}.${"A".repeat(22)}`);
  await expect(page.getByText("LINE 帳號已與 AI Box 帳號「allow-user」完成連結")).toBeVisible();
  expect(confirms).toBe(1);
  expect(legacyReads).toBe(0);
  expect(redirects).toBe(0);
  await expect(page.getByRole("button", { name: "確認並返回 LINE" })).toHaveCount(0);
  expect(await page.evaluate(({ flow, protocol }) => [location.hash,
    sessionStorage.getItem(flow), sessionStorage.getItem(protocol)],
  { flow: FLOW_STORAGE_KEY, protocol: FLOW_PROTOCOL_STORAGE_KEY })).toEqual(["", null, null]);
});

test("V3 malformed 200 after cookie tombstone does not promise a retryable flow", async ({ page }) => {
  await seedOidcSession(page);
  const cookieName = `aibox-line-handoff-test-v3-${FLOW_ID}`;
  await page.context().addCookies([{
    name: cookieName, value: `lald3.v1.${"A".repeat(16)}.${"A".repeat(22)}`,
    domain: "127.0.0.1", path: "/api/v1/integrations/line/account-links",
    httpOnly: true, sameSite: "Strict", secure: false,
  }]);
  await page.addInitScript(({ flowKey, protocolKey, flowId }) => {
    sessionStorage.setItem(flowKey, flowId);
    sessionStorage.setItem(protocolKey, "V3");
  }, { flowKey: FLOW_STORAGE_KEY, protocolKey: FLOW_PROTOCOL_STORAGE_KEY, flowId: FLOW_ID });
  let confirms = 0;
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirms += 1;
    expect(route.request().headers().cookie).toContain(cookieName);
    await route.fulfill({ status: 200, contentType: "application/json",
      headers: { "Set-Cookie": `${cookieName}=; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=0` },
      body: '{"version":"V3","status":"COMPLETED"' });
  });
  await page.goto("/line/account-link");
  await expect(page.getByText("伺服器完成結果無法驗證，請回到 LINE 重新開始。")).toBeVisible();
  await expect(page.getByRole("button", { name: "重試完成連結" })).toHaveCount(0);
  expect(confirms).toBe(1);
  expect((await page.context().cookies()).some(cookie => cookie.name === cookieName)).toBe(false);
  expect(await page.evaluate(({ flow, protocol }) => [sessionStorage.getItem(flow), sessionStorage.getItem(protocol)],
    { flow: FLOW_STORAGE_KEY, protocol: FLOW_PROTOCOL_STORAGE_KEY })).toEqual([null, null]);
  expect(page.url()).toContain("/line/account-link");
});

for (const status of [400, 404, 401, 503]) {
  test(`V3 completion ${status} retains only retryable flows without redirect`, async ({ page }) => {
    await seedOidcSession(page);
    await page.addInitScript(({ flowKey, protocolKey, flowId }) => {
      sessionStorage.setItem(flowKey, flowId);
      sessionStorage.setItem(protocolKey, "V3");
    }, { flowKey: FLOW_STORAGE_KEY, protocolKey: FLOW_PROTOCOL_STORAGE_KEY, flowId: FLOW_ID });
    let confirms = 0;
    await page.route(`**${CONFIRM_PATH}`, async (route) => {
      confirms += 1;
      await route.fulfill({ status: confirms === 1 ? status : 200,
        contentType: "application/json", body: JSON.stringify(confirms === 1
          ? { detail: { code: "TEST_FAILURE", message: "測試回應" } }
          : { version: "V3", status: "COMPLETED", account_display_name: "allow-user" }) });
    });
    await page.goto("/line/account-link");
    if (status === 400 || status === 404) {
      await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
    } else if (status === 401) {
      await expect(page.getByRole("button", { name: "使用公司帳號繼續" })).toBeVisible();
      expect(await page.evaluate((key) => sessionStorage.getItem(key), OIDC_STORAGE_KEY)).toBeNull();
    } else {
      await expect(page.getByRole("button", { name: "重試完成連結" })).toBeVisible();
    }
    expect(confirms).toBe(1);
    expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY))
      .toBe(status === 400 || status === 404 ? null : FLOW_ID);
    expect(page.url()).toContain("/line/account-link");
    if (status === 503) {
      await page.getByRole("button", { name: "重試完成連結" }).click();
      await expect(page.getByText("LINE 帳號已與 AI Box 帳號「allow-user」完成連結")).toBeVisible();
      expect(confirms).toBe(2);
    }
  });
}

test("V3 AI Box OIDC callback automatically completes without second confirmation", async ({ page }) => {
  const oidc = await installOidcMock(page);
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    expect(route.request().method()).toBe("POST");
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }) });
  });
  let confirms = 0;
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirms += 1;
    expect(route.request().headers().authorization).toBe("Bearer oidc-access-token");
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ version: "V3", status: "COMPLETED", account_display_name: "allow-user" }) });
  });
  await page.goto(`/line/account-link#handoff=lald3.v1.${"A".repeat(16)}.${"A".repeat(22)}`);
  await page.getByRole("button", { name: "使用公司帳號繼續" }).click();
  await expect(page.getByText("LINE 帳號已與 AI Box 帳號「allow-user」完成連結")).toBeVisible();
  expect(confirms).toBe(1);
  expect(oidc.tokenCount).toBe(1);
  expect(page.url()).toContain("/line/account-link");
  expect(page.url()).not.toContain("access.line.me");
});

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: "00000000-0000-0000-0000-000000000004",
        display_name: "LINE Link User",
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
});

test("confirmation identifies the AI Box account before linking", async ({ page }) => {
  await seedOidcSession(page);
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);

  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await expect(page.getByText("將連結至 AI Box 帳號「LINE Link User」")).toBeVisible();
});

test("existing Web account switch keeps an unconfirmed LINE flow for the correct account", async ({ page }) => {
  const oidc = await installOidcMock(page, { includeIssuer: true });
  let switched = false;
  let confirmCount = 0;
  page.on("request", (request) => {
    if (request.url() === OIDC_TOKEN_PATH) {
      switched = true;
    }
  });
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: switched ? "00000000-0000-0000-0000-000000000006" : "00000000-0000-0000-0000-000000000004",
        display_name: switched ? "allow-user" : "AI Box 管理員",
        tenant_id: "00000000-0000-0000-0000-000000000001",
        membership_id: switched ? "00000000-0000-0000-0000-000000000007" : "00000000-0000-0000-0000-000000000005",
        membership_status: "ACTIVE",
        department_id: null,
        roles: switched ? [] : ["TENANT_ADMIN"],
        identity_provider: "KEYCLOAK",
        authentication_assurance: "STANDARD",
      }),
    });
  });
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 500, body: "" });
  });

  await page.goto("/");
  await page.evaluate((storageKey) => {
    window.sessionStorage.setItem(storageKey, JSON.stringify({
      access_token: "line-flow-access-token",
      token_type: "Bearer",
      scope: "openid profile email",
      profile: {
        iss: "http://localhost:8081/realms/aibox",
        aud: "ai-box-web",
        sub: "line-link-subject",
        preferred_username: "line-link-user",
      },
      expires_at: 4_102_444_800,
    }));
  }, OIDC_STORAGE_KEY);
  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await expect(page.getByText("將連結至 AI Box 帳號「AI Box 管理員」")).toBeVisible();

  await page.goto("/");
  await page.getByRole("button", { name: "登出本機 Session" }).click();
  await page.getByRole("button", { name: "使用其他公司帳號登入" }).click({ noWaitAfter: true });
  await expect.poll(() => oidc.tokenCount).toBe(1);
  expect(new URL(oidc.authorizationUrl).searchParams.get("prompt")).toBe("login");
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);

  await page.goto("/line/account-link");
  await expect(page.getByText("將連結至 AI Box 帳號「allow-user」")).toBeVisible();
  expect(confirmCount).toBe(0);
});

test("confirmation stays unavailable when the AI Box account cannot be identified", async ({ page }) => {
  await seedOidcSession(page);
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route("**/api/v1/me", async (route) => {
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ detail: "目前無法核對帳號" }),
    });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);

  await expect(page.getByText("目前無法核對帳號")).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE/u })).toHaveCount(0);
});

test("authenticated user sees current LINE link state and can revoke it", async ({ page }) => {
  const accessToken = "line-self-service-access-token";
  let linked = true;
  let statusUnavailable = false;
  let deleteAuthorization = "";
  await seedOidcSession(page, accessToken);
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/identity/line-link") {
      expect(route.request().headers().authorization).toBe(`Bearer ${accessToken}`);
      if (route.request().method() === "DELETE") {
        deleteAuthorization = route.request().headers().authorization ?? "";
        linked = false;
        await route.fulfill({ status: 204, body: "" });
        return;
      }
      if (statusUnavailable) {
        await route.fulfill({
          status: 503,
          contentType: "application/json",
          body: JSON.stringify({ detail: "LINE link status temporarily unavailable" }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ linked }),
      });
      return;
    }
    if (path === "/api/v1/me") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          user_id: "00000000-0000-0000-0000-000000000004",
          display_name: "LINE Link User",
          tenant_id: "00000000-0000-0000-0000-000000000001",
          membership_id: "00000000-0000-0000-0000-000000000005",
          membership_status: "ACTIVE",
          department_id: null,
          roles: ["TENANT_ADMIN"],
          identity_provider: "KEYCLOAK",
          authentication_assurance: "STANDARD",
        }),
      });
      return;
    }
    if (path === "/api/v1/tenant") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          tenant_id: "00000000-0000-0000-0000-000000000001",
          name: "LINE Demo Enterprise",
          status: "ACTIVE",
        }),
      });
      return;
    }
    if (path === "/api/v1/knowledge-bases/current") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          knowledge_base_id: "00000000-0000-0000-0000-000000000010",
          name: "Enterprise Knowledge",
          status: "ACTIVE",
        }),
      });
      return;
    }
    if (path === "/api/v1/health" || path === "/api/v1/runtime/health") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "HEALTHY", checks: { application: true } }),
      });
      return;
    }
    if (path === "/api/v1/version") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          app_name: "AI Box",
          version: "test",
          environment: "TEST",
          deployment_mode: "CUSTOMER_OWNED_CLOUD_PRIVATE",
        }),
      });
      return;
    }
    await route.fulfill({ status: 404, body: "" });
  });

  await page.goto("/");
  await expect(page.getByText("LINE 已連結", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "解除 LINE 連結" }).click();
  await expect(page.getByText("尚未連結", { exact: true })).toBeVisible();
  expect(deleteAuthorization).toBe(`Bearer ${accessToken}`);

  statusUnavailable = true;
  await page.reload();
  await expect(page.getByText("連結狀態無法確認", { exact: true })).toBeVisible();
  await expect(page.getByText("LINE 已連結", { exact: true })).toHaveCount(0);
  await expect(page.getByText("尚未連結", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "解除 LINE 連結" })).toHaveCount(0);
  await expect(page.getByText(/請在 LINE 官方帳號傳送/u)).toHaveCount(0);
});

test("pre-React entry scrubs before bootstrap and never persists or renders the capsule", async ({ page }) => {
  let requestUrlAtBootstrap = "";
  let bootstrapCount = 0;
  const forbiddenApplicationRequests: string[] = [];
  page.on("request", (request) => {
    if (/\/api\/v1\/(?:health|runtime\/health|version|me|tenant)$/u.test(new URL(request.url()).pathname)) {
      forbiddenApplicationRequests.push(request.url());
    }
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    bootstrapCount += 1;
    requestUrlAtBootstrap = page.url();
    await fulfillBootstrapOrInspect(route);
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);

  await expect(page).toHaveURL(/\/line\/account-link$/u);
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  expect(requestUrlAtBootstrap).toMatch(/\/line\/account-link$/u);
  expect(bootstrapCount).toBe(1);
  expect(forbiddenApplicationRequests).toEqual([]);
  await expect(page.locator("body")).not.toContainText(HANDOFF);

  const storage = await page.evaluate(() => Object.fromEntries(Object.entries(window.sessionStorage)));
  expect(storage).toEqual({ [FLOW_STORAGE_KEY]: FLOW_ID });
  expect(JSON.stringify(storage)).not.toContain(HANDOFF);

  await page.reload();
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  expect(bootstrapCount).toBe(1);
});

test("invalid fragment is scrubbed without bootstrap, OIDC, or ordinary application requests", async ({ page }) => {
  const observed: string[] = [];
  page.on("request", (request) => {
    const pathname = new URL(request.url()).pathname;
    if (pathname.startsWith("/api/") || pathname.includes("/protocol/openid-connect/")) {
      observed.push(request.url());
    }
  });

  await page.goto("/line/account-link#handoff=lalh1.v1.bad%2Ealias");

  await expect(page).toHaveURL(/\/line\/account-link$/u);
  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  expect(observed).toEqual([]);
});

test("real UserManager preserves only the fixed LINE marker, scrubs before a slow exchange, and keeps the HttpOnly flow cookie off OIDC and assets", async ({ page, context }) => {
  let releaseToken!: () => void;
  const tokenGate = new Promise<void>((resolve) => {
    releaseToken = resolve;
  });
  const sessionWrites = await captureSessionStorageWrites(page);
  const callbackCookies: string[] = [];
  let inspectCookie = "";
  let assetCookie = "";
  let assetReferer = "";
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/auth/callback") {
      callbackCookies.push(request.headers().cookie ?? "");
    }
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "Set-Cookie": flowCookie(FLOW_ID) },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
      });
      return;
    }
    inspectCookie = route.request().headers().cookie ?? "";
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }),
    });
  });
  await page.route("**/callback-asset-probe.svg", async (route) => {
    assetCookie = route.request().headers().cookie ?? "";
    assetReferer = route.request().headers().referer ?? "";
    await route.fulfill({
      status: 200,
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>',
    });
  });
  const oidc = await installOidcMock(page, {
    includeIssuer: true,
    sessionState: "session+state-canary",
    tokenGate,
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  const browserCookie = (await context.cookies()).find((cookie) => cookie.name === flowCookieName(FLOW_ID));
  expect(browserCookie).toMatchObject({
    httpOnly: true,
    path: "/api/v1/integrations/line/account-links",
    sameSite: "Strict",
  });
  expect(await page.evaluate(() => document.cookie)).not.toContain(flowCookieName(FLOW_ID));

  const loginClick = page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect.poll(() => oidc.tokenCount).toBe(1);
  expect(page.url()).toBe("http://127.0.0.1:4173/auth/callback");
  expect(oidc.tokenPageHref).toBe("http://127.0.0.1:4173/auth/callback");
  expect(oidc.tokenHistoryHref).toBe("http://127.0.0.1:4173/auth/callback");
  expect(oidc.authorizationCookie).not.toContain(flowCookieName(FLOW_ID));
  expect(callbackCookies).not.toHaveLength(0);
  expect(callbackCookies.every((cookie) => !cookie.includes(flowCookieName(FLOW_ID)))).toBe(true);

  await page.evaluate(async () => {
    await new Promise<void>((resolve) => {
      const image = new Image();
      image.onload = () => resolve();
      image.onerror = () => resolve();
      image.src = "/callback-asset-probe.svg";
      document.body.append(image);
    });
  });
  expect(assetCookie).not.toContain(flowCookieName(FLOW_ID));
  expect(assetReferer).toBe("http://127.0.0.1:4173/auth/callback");
  expect(assetReferer).not.toContain("callback-query-canary-code");

  releaseToken();
  await loginClick;
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  expect(inspectCookie).toContain(`${flowCookieName(FLOW_ID)}=`);
  expect(oidc.tokenBody).toContain("grant_type=authorization_code");
  expect(oidc.tokenBody).toContain("code=callback-query-canary-code");
  expect(oidc.tokenBody).toMatch(/(?:^|&)code_verifier=[A-Za-z0-9_-]{96}(?:&|$)/u);
  expect(oidc.userInfoCount).toBe(1);
  expect(new URL(oidc.callbackUrl).searchParams.get("iss")).toBe(OIDC_AUTHORITY);
  expect(new URL(oidc.callbackUrl).searchParams.get("session_state")).toBe("session+state-canary");

  await expect.poll(() => sessionWrites.some(({ key }) => key === OIDC_STORAGE_KEY)).toBe(true);
  const transactionWrite = sessionWrites.find(({ key, value }) => {
    if (!key.startsWith("oidc.") || key === OIDC_STORAGE_KEY) {
      return false;
    }
    return (JSON.parse(value) as { request_type?: string }).request_type === "si:r";
  });
  expect(transactionWrite).toBeDefined();
  const transaction = JSON.parse(transactionWrite!.value) as {
    data: unknown;
    redirect_uri: string;
  };
  expect(transaction.data).toEqual({ flow: FLOW_MARKER, flow_id: FLOW_ID });
  expect(transaction.redirect_uri).toBe("http://127.0.0.1:4173/auth/callback");
  expect(transactionWrite!.value).not.toContain(HANDOFF);
  expect(transactionWrite!.value).not.toContain("return_url");
  expect(oidc.authorizationUrl).not.toContain(FLOW_MARKER);
  expect(oidc.authorizationUrl).not.toContain(FLOW_ID);
  expect(oidc.authorizationUrl).not.toContain(HANDOFF);

  const stored = await page.evaluate(() => ({
    local: Object.fromEntries(Object.entries(window.localStorage)),
    session: Object.fromEntries(Object.entries(window.sessionStorage)),
  }));
  expect(stored.local).toEqual({});
  expect(Object.keys(stored.session).sort()).toEqual([FLOW_STORAGE_KEY, OIDC_STORAGE_KEY].sort());
  expect(stored.session[FLOW_STORAGE_KEY]).toBe(FLOW_ID);
  const storedUser = JSON.parse(stored.session[OIDC_STORAGE_KEY]) as {
    session_state: string;
    state?: unknown;
  };
  expect(storedUser.session_state).toBe("session+state-canary");
  expect(storedUser.state).toBeUndefined();
  expect(JSON.stringify(stored)).not.toContain(HANDOFF);
});

test("real UserManager accepts a normal callback without iss and returns to the application", async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/health" || path === "/api/v1/runtime/health") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "HEALTHY", checks: { application: true } }),
      });
      return;
    }
    if (path === "/api/v1/version") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          app_name: "AI Box",
          version: "test",
          environment: "TEST",
          deployment_mode: "CUSTOMER_OWNED_CLOUD_PRIVATE",
        }),
      });
      return;
    }
    await route.fulfill({
      status: 403,
      contentType: "application/json",
      body: JSON.stringify({ detail: "identity not bootstrapped" }),
    });
  });
  const oidc = await installOidcMock(page, {
    includeIssuer: false,
    sessionState: "normal-session-state",
  });

  await page.goto("/");
  await page.getByRole("button", { name: "開始登入" }).click({ noWaitAfter: true });
  await expect.poll(() => oidc.userInfoCount).toBe(1);
  await expect.poll(() => page.url()).toBe("http://127.0.0.1:4173/");
  await expect.poll(
    () => page.evaluate((key) => window.sessionStorage.getItem(key), OIDC_STORAGE_KEY),
  ).not.toBeNull();

  expect(new URL(oidc.callbackUrl).searchParams.has("iss")).toBe(false);
  expect(new URL(oidc.callbackUrl).searchParams.get("session_state")).toBe("normal-session-state");
  const storedUser = await page.evaluate((key) => JSON.parse(window.sessionStorage.getItem(key) ?? "null"), OIDC_STORAGE_KEY);
  expect(storedUser.session_state).toBe("normal-session-state");
  expect(storedUser.state).toBeUndefined();
  expect(await page.evaluate((key) => window.sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
});

for (const includeIssuer of [false, true] as const) {
  test(`real UserManager handles an OIDC error callback with iss ${includeIssuer ? "present" : "absent"} without token exchange`, async ({ page }) => {
    await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
    const oidc = await installOidcMock(page, {
      response: "error",
      includeIssuer,
      sessionState: "error-session-state",
    });

    await page.goto(`/line/account-link#handoff=${HANDOFF}`);
    await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
    await expect(page).toHaveURL(/\/$/u);

    expect(new URL(oidc.callbackUrl).searchParams.has("iss")).toBe(includeIssuer);
    expect(new URL(oidc.callbackUrl).searchParams.get("session_state")).toBe("error-session-state");
    expect(oidc.tokenCount).toBe(0);
    expect(oidc.userInfoCount).toBe(0);
    expect(await page.evaluate((key) => window.sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
  });
}

test("a failed token exchange starts only after the callback URL and current history entry are clean", async ({ page }) => {
  let releaseToken!: () => void;
  const tokenGate = new Promise<void>((resolve) => {
    releaseToken = resolve;
  });
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  const oidc = await installOidcMock(page, {
    includeIssuer: false,
    sessionState: "failed-exchange-session",
    tokenGate,
    failToken: true,
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  const loginClick = page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect.poll(() => oidc.tokenCount).toBe(1);

  expect(oidc.tokenPageHref).toBe("http://127.0.0.1:4173/auth/callback");
  expect(oidc.tokenHistoryHref).toBe("http://127.0.0.1:4173/auth/callback");
  expect(page.url()).toBe("http://127.0.0.1:4173/auth/callback");
  expect(page.url()).not.toContain("callback-query-canary-code");
  releaseToken();
  await loginClick;
  await expect(page).toHaveURL(/\/$/u);
  expect(oidc.userInfoCount).toBe(0);
});

test("a valid OIDC transaction with a swapped per-tab flow fails closed", async ({ page }) => {
  await page.addInitScript(
    ({ callbackPath, storageKey, replacementFlow }) => {
      if (window.location.pathname === callbackPath) {
        window.sessionStorage.setItem(storageKey, replacementFlow);
      }
    },
    {
      callbackPath: "/auth/callback",
      storageKey: FLOW_STORAGE_KEY,
      replacementFlow: SECOND_FLOW_ID,
    },
  );
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  const oidc = await installOidcMock(page, { includeIssuer: true });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect(page).toHaveURL(/\/$/u);

  expect(oidc.tokenCount).toBe(1);
  expect(oidc.userInfoCount).toBe(1);
  expect(await page.evaluate((key) => window.sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
  expect(await page.evaluate((key) => window.sessionStorage.getItem(key), OIDC_STORAGE_KEY)).toBeNull();
});

test("a consumed OIDC callback cannot replay the LINE flow", async ({ page }) => {
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  const oidc = await installOidcMock(page, {
    includeIssuer: true,
    sessionState: "replay-session-state",
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  expect(oidc.tokenCount).toBe(1);

  await page.goto(oidc.callbackUrl);
  await expect(page).toHaveURL(/\/$/u);
  expect(oidc.tokenCount).toBe(1);
  expect(await page.evaluate((key) => window.sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
});

test("authenticated confirmation discloses ACL boundary and submits the fixed form once", async ({ page }) => {
  await seedOidcSession(page);
  let confirmCount = 0;
  let redirectBody = "";
  let externalMethod = "";
  const externalReferrers: string[] = [];
  page.on("request", (request) => {
    if (request.url().startsWith("https://access.line.me/")) {
      externalReferrers.push(request.headers().referer ?? "");
    }
  });

  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    expect(route.request().headers()["x-aibox-link-flow"]).toBe(FLOW_ID);
    expect(route.request().headers()["x-aibox-link-confirm"]).toBe("1");
    await route.fulfill({
      status: 204,
      headers: {
        "Set-Cookie": `${flowCookieName(FLOW_ID).replace("handoff", "redirect")}=opaque-redirect-ticket; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=45`,
      },
      body: "",
    });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectBody = route.request().postData() ?? "";
    const headers = await route.request().allHeaders();
    expect(headers.cookie).toContain(
      `${flowCookieName(FLOW_ID).replace("handoff", "redirect")}=opaque-redirect-ticket`,
    );
    expect(headers.origin).toBe("http://127.0.0.1:4173");
    expect(headers["content-type"]).toBe("application/x-www-form-urlencoded");
    await route.fulfill({
      status: 303,
      headers: {
        Location: "https://access.line.me/dialog/bot/accountLink?linkToken=test-link&nonce=test-nonce",
      },
      body: "",
    });
  });
  await page.route("https://access.line.me/**", async (route) => {
    externalMethod = route.request().method();
    await route.fulfill({ status: 200, contentType: "text/html", body: "<p>LINE test boundary</p>" });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await expect(page.getByText("不會擴張權限", { exact: true })).toBeVisible();
  await expect(page.getByText("可以解除連結", { exact: true })).toBeVisible();
  await expect(page.getByText(/Tenant、Membership 與文件 ACL/u)).toBeVisible();
  await expect(page.locator("body")).not.toContainText("test-link");
  await expect(page.locator("body")).not.toContainText("test-nonce");

  await page.getByRole("button", { name: /確認並返回 LINE/u }).dblclick();
  await expect.poll(() => externalMethod).toBe("GET");
  expect(externalReferrers).not.toHaveLength(0);
  expect(externalReferrers[0]).toBe("");
  expect(externalReferrers.every((value) => !value.startsWith("http://127.0.0.1:4173"))).toBe(true);
  expect(confirmCount).toBe(1);
  expect(redirectBody).toBe(`intent=redirect&flow_id=${FLOW_ID}`);
});

test("expiry is presented in Taiwan time with a presentation-only countdown", async ({ page }) => {
  await page.clock.install({ time: new Date("2030-01-02T03:02:05Z") });
  await seedOidcSession(page);
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "Set-Cookie": flowCookie(FLOW_ID) },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }),
    });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);

  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await expect(page.getByText("台灣時間 11:04:05 到期", { exact: true })).toBeVisible();
  await expect(page.getByText("約剩 02:00", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("2030-01-02T03:04:05Z");

  await page.clock.runFor(1_000);
  await expect(page.getByText("約剩 01:59", { exact: true })).toBeVisible();
});

test("V2 uses trusted server time for countdown and re-inspects on foreground without bootstrap", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-01-01T00:00:00Z") });
  await seedV2Flow(page);
  let getCount = 0;
  let postCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "POST") {
      postCount += 1;
      await route.fulfill({ status: 500, body: "" });
      return;
    }
    getCount += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await expect(page.getByText("確認期限", { exact: true })).toBeVisible();
  await expect(page.getByText("約剩 01:00:00", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("短效確認");

  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => getCount).toBe(2);
  expect(postCount).toBe(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
});

test("V2 pending inspection is visible and never silently waits", async ({ page }) => {
  await seedV2Flow(page);
  let releaseInspection!: () => void;
  const inspectionGate = new Promise<void>((resolve) => {
    releaseInspection = resolve;
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await inspectionGate;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("ISSUING")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "正在核對安全連結" })).toBeVisible();
  await expect(page.getByText(/請保持這個頁面開啟/u)).toBeVisible();
  releaseInspection();
  await expect(page.getByRole("heading", { name: "正在建立 LINE 一次性連結" })).toBeVisible();
});

test("V2 401 relogin preserves the flow and performs inspect without a new bootstrap", async ({ page }) => {
  await seedV2Flow(page);
  const oidc = await installOidcMock(page, { includeIssuer: true });
  let getCount = 0;
  let bootstrapCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "POST") {
      bootstrapCount += 1;
      await route.fulfill({ status: 500, body: "" });
      return;
    }
    getCount += 1;
    if (getCount === 1) {
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: { code: "AUTHENTICATION_REQUIRED", message: "登入已失效。" } }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();

  expect(oidc.tokenCount).toBe(1);
  expect(getCount).toBe(2);
  expect(bootstrapCount).toBe(0);
  expect(new URL(oidc.authorizationUrl).searchParams.has("prompt")).toBe(false);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
  await expect(page.getByText("約剩 01:00:00", { exact: true })).toBeVisible();
});

test("V2 wrong-account rejection preserves the flow and recovers through company login", async ({ page }) => {
  await seedV2Flow(page, "wrong-company-account-token");
  const oidc = await installOidcMock(page, { includeIssuer: true });
  let getCount = 0;
  let mutationCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() !== "GET") {
      mutationCount += 1;
      await route.fulfill({ status: 500, body: "" });
      return;
    }
    getCount += 1;
    if (getCount === 1) {
      await route.fulfill({
        status: 404,
        contentType: "application/json",
        body: JSON.stringify({ detail: { code: "LINE_ACCOUNT_LINK_NOT_FOUND" } }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto("/line/account-link");

  await expect(page.getByRole("heading", { name: "目前無法驗證連結狀態" })).toBeVisible();
  await expect(page.getByText(/目前登入帳號或連結狀態無法核對/u)).toBeVisible();
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_PROTOCOL_STORAGE_KEY)).toBe("V2");
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);

  await page.getByRole("button", { name: "改用公司帳號登入" }).click({ noWaitAfter: true });
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  expect(oidc.tokenCount).toBe(1);
  expect(getCount).toBeGreaterThanOrEqual(2);
  expect(mutationCount).toBe(0);
  expect(new URL(oidc.authorizationUrl).searchParams.get("prompt")).toBe("login");
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_PROTOCOL_STORAGE_KEY)).toBe("V2");
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
});

for (const status of [400, 404]) {
  test(`V1 inspection ${status} keeps the original restart behavior`, async ({ page }) => {
    await seedOidcSession(page);
    await page.route(`**${HANDOFF_PATH}`, async (route) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
        });
        return;
      }
      await route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify({ detail: { code: "LINE_ACCOUNT_LINK_INVALID" } }),
      });
    });

    await page.goto(`/line/account-link#handoff=${HANDOFF}`);

    await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
    await expect(page.getByText("這次安全連結已無法使用，請回到 LINE 重新開始。"))
      .toBeVisible();
    expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
  });
}

test("V2 cancellation retains the flow capability and reads the durable terminal state", async ({ page }) => {
  await seedV2Flow(page);
  let cancelled = false;
  const methods: string[] = [];
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    methods.push(route.request().method());
    if (route.request().method() === "DELETE") {
      cancelled = true;
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(cancelled ? "CANCELLED" : "READY")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await page.getByRole("button", { name: /取\s*消/u }).click();

  await expect(page.getByRole("heading", { name: "此次 LINE 帳號連結已取消" })).toBeVisible();
  expect(methods).toEqual(["GET", "DELETE", "GET"]);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
  expect((await page.context().cookies()).some(
    ({ name }) => name === v2FlowCookieName(FLOW_ID),
  )).toBe(true);
});

test("a newer V2 cancellation readback cannot be overwritten by an older READY inspection", async ({ page }) => {
  await seedV2Flow(page);
  let getCount = 0;
  let cancelled = false;
  let signalDeleteStarted!: () => void;
  let releaseDelete!: () => void;
  let releaseStaleReady!: () => void;
  const deleteStarted = new Promise<void>((resolve) => {
    signalDeleteStarted = resolve;
  });
  const deleteGate = new Promise<void>((resolve) => {
    releaseDelete = resolve;
  });
  const staleReadyGate = new Promise<void>((resolve) => {
    releaseStaleReady = resolve;
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      signalDeleteStarted();
      await deleteGate;
      cancelled = true;
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    getCount += 1;
    if (getCount === 2) {
      await staleReadyGate;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(v2Inspection("READY")),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(cancelled ? "CANCELLED" : "READY")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await page.getByRole("button", { name: /取\s*消/u }).click();
  await deleteStarted;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => getCount).toBe(2);
  releaseDelete();

  await expect(page.getByRole("heading", { name: "此次 LINE 帳號連結已取消" })).toBeVisible();
  releaseStaleReady();
  await expect.poll(() => getCount).toBe(3);
  await page.waitForTimeout(50);
  await expect(page.getByRole("heading", { name: "此次 LINE 帳號連結已取消" })).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE/u })).toHaveCount(0);
});

test("V2 401 remains an explicit reauthentication state when removeUser rejects", async ({ page }) => {
  await seedV2Flow(page);
  await page.addInitScript(({ oidcStorageKey }) => {
    const originalRemoveItem = Storage.prototype.removeItem;
    Storage.prototype.removeItem = function removeItem(key: string): void {
      if (this === window.sessionStorage && key === oidcStorageKey) {
        throw new Error("bounded test storage failure");
      }
      originalRemoveItem.call(this, key);
    };
  }, { oidcStorageKey: OIDC_STORAGE_KEY });
  const pageErrors: Error[] = [];
  page.on("pageerror", (error) => pageErrors.push(error));
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({ detail: { code: "AUTHENTICATION_REQUIRED", message: "登入已失效。" } }),
    });
  });

  await page.goto("/line/account-link");

  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  await expect(page.getByText(/無法自動清除已失效的登入狀態/u)).toBeVisible();
  await expect(page.getByRole("button", { name: /使用公司帳號繼續/u })).toBeEnabled();
  expect(pageErrors).toEqual([]);
});

test("V2 exact deadline revokes stale actions and performs one reconciliation GET", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-01-01T00:00:00Z") });
  await seedV2Flow(page);
  let getCount = 0;
  let confirmCount = 0;
  let releaseExpired!: () => void;
  const expiredGate = new Promise<void>((resolve) => {
    releaseExpired = resolve;
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    getCount += 1;
    if (getCount === 2) {
      await expiredGate;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(v2Inspection("EXPIRED", {
          server_time: "2030-01-02T03:04:06.654321Z",
          expires_at: "2030-01-02T03:04:06.654321Z",
        })),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY", {
        expires_at: "2030-01-02T03:04:06.654321Z",
      })),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 204, body: "" });
  });

  await page.goto("/line/account-link");
  await expect(page.getByText("約剩 00:00:01", { exact: true })).toBeVisible();
  await page.evaluate(() => {
    (window as typeof window & { staleConfirm?: HTMLButtonElement }).staleConfirm =
      [...document.querySelectorAll("button")]
        .find((button) => button.textContent?.includes("確認並返回 LINE"));
  });
  await page.clock.runFor(1_000);

  await expect.poll(() => getCount).toBe(2);
  await expect(page.getByRole("heading", { name: "期限已到，正在重新核對" })).toBeVisible();
  await page.evaluate(() => {
    (window as typeof window & { staleConfirm?: HTMLButtonElement }).staleConfirm?.click();
  });
  await page.clock.runFor(5_000);
  expect(getCount).toBe(2);
  expect(confirmCount).toBe(0);

  releaseExpired();
  await expect(page.getByRole("heading", { name: "確認期限已結束" })).toBeVisible();
});

test("unauthenticated lalh2 cancellation retains its flow until login reads CANCELLED", async ({ page }) => {
  const oidc = await installOidcMock(page, { includeIssuer: true });
  const methods: string[] = [];
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    methods.push(route.request().method());
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "set-cookie": v2FlowCookie(FLOW_ID) },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
      });
      return;
    }
    if (route.request().method() === "DELETE") {
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("CANCELLED")),
    });
  });

  await page.goto(`/line/account-link#handoff=${V2_HANDOFF}`);
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  await page.getByRole("button", { name: "取消這次連結" }).click();
  await expect(page.getByText(/取消已送出.*登入後核對最終狀態/u)).toBeVisible();
  await expect(page.getByRole("button", { name: "取消這次連結" })).toHaveCount(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);

  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect(page.getByRole("heading", { name: "此次 LINE 帳號連結已取消" })).toBeVisible();
  expect(oidc.tokenCount).toBe(1);
  expect(methods).toEqual(["POST", "DELETE", "GET"]);
});

test("ambiguous V2 DELETE disables actions and performs readback without another mutation", async ({ page }) => {
  await seedV2Flow(page);
  let getCount = 0;
  let deleteCount = 0;
  let confirmCount = 0;
  let releaseCancelled!: () => void;
  const cancelledGate = new Promise<void>((resolve) => {
    releaseCancelled = resolve;
  });
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      deleteCount += 1;
      await route.abort("connectionfailed");
      return;
    }
    getCount += 1;
    if (getCount === 2) {
      await cancelledGate;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(getCount === 1 ? "READY" : "CANCELLED")),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 204, body: "" });
  });

  await page.goto("/line/account-link");
  await page.getByRole("button", { name: /取\s*消/u }).click();

  await expect(page.getByRole("heading", { name: "正在核對取消結果" })).toBeVisible();
  await expect(page.getByText(/不會重複送出取消或確認/u)).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE/u })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /取\s*消/u })).toHaveCount(0);
  releaseCancelled();
  await expect(page.getByRole("heading", { name: "此次 LINE 帳號連結已取消" })).toBeVisible();
  expect(deleteCount).toBe(1);
  expect(confirmCount).toBe(0);
  expect(getCount).toBe(2);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
});

test("a V2 flow rejects a valid V1 inspection without switching protocol or exposing actions", async ({ page }) => {
  await seedV2Flow(page);
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }),
    });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.abort();
  });

  await page.goto("/line/account-link");

  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  await expect(page.getByText(/協定版本與這個流程不一致/u)).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);
  expect(redirectCount).toBe(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_PROTOCOL_STORAGE_KEY)).toBe("V2");
});

test("a V1 flow rejects a valid V2 inspection without switching protocol or redirecting", async ({ page }) => {
  await seedOidcSession(page);
  await page.context().addCookies([{
    name: flowCookieName(FLOW_ID),
    value: `opaque-browser-envelope-${FLOW_ID}`,
    domain: "127.0.0.1",
    path: "/api/v1/integrations/line/account-links",
    httpOnly: true,
    sameSite: "Strict",
    secure: false,
  }]);
  await page.addInitScript(
    ({ key, flowId }) => sessionStorage.setItem(key, flowId),
    { key: FLOW_STORAGE_KEY, flowId: FLOW_ID },
  );
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("WAITING_LINE", { can_redirect: true })),
    });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.abort();
  });

  await page.goto("/line/account-link");

  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  await expect(page.getByText(/協定版本與這個流程不一致/u)).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);
  expect(redirectCount).toBe(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_PROTOCOL_STORAGE_KEY)).toBeNull();
});

test("V2 cancellation readback fence survives reload and a transient READY response", async ({ page }) => {
  await seedV2Flow(page);
  let getCount = 0;
  let deleteCount = 0;
  let confirmCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      deleteCount += 1;
      await route.abort("connectionfailed");
      return;
    }
    getCount += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 204, body: "" });
  });

  await page.goto("/line/account-link");
  await page.getByRole("button", { name: /取\s*消/u }).click();
  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_CANCEL_READBACK:${FLOW_ID}`);

  await page.reload();
  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);
  expect(deleteCount).toBe(1);
  expect(confirmCount).toBe(0);
  expect(getCount).toBe(3);
});

test("V2 cancellation fence survives OIDC return when the server still reports READY", async ({ page }) => {
  const oidc = await installOidcMock(page, { includeIssuer: true });
  let deleteCount = 0;
  let getCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "POST") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "set-cookie": v2FlowCookie(FLOW_ID) },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
      });
      return;
    }
    if (route.request().method() === "DELETE") {
      deleteCount += 1;
      await route.fulfill({ status: 503, contentType: "application/json", body: "{}" });
      return;
    }
    getCount += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto(`/line/account-link#handoff=${V2_HANDOFF}`);
  await page.getByRole("button", { name: "取消這次連結" }).click();
  await expect(page.getByText(/取消已送出.*登入後核對最終狀態/u)).toBeVisible();
  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });

  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);
  expect(oidc.tokenCount).toBe(1);
  expect(deleteCount).toBe(1);
  expect(getCount).toBe(1);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_CANCEL_READBACK:${FLOW_ID}`);
});

test("V2 ambiguous confirmation performs readback only and renders UNKNOWN without redirect", async ({ page }) => {
  await seedV2Flow(page);
  let getCount = 0;
  let confirmCount = 0;
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    getCount += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(getCount === 1 ? "READY" : "UNKNOWN")),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.abort("connectionfailed");
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.fulfill({ status: 500, body: "" });
  });

  await page.goto("/line/account-link");
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  await expect(page.getByText(/只會讀取既有結果，不會重新送出確認/u)).toBeVisible();
  expect(confirmCount).toBe(1);
  expect(getCount).toBe(2);
  expect(redirectCount).toBe(0);
});

test("V2 redirect persists a readback fence and never submits twice after return or reload", async ({ page }) => {
  await seedV2Flow(page);
  let getCount = 0;
  let confirmCount = 0;
  let redirectCount = 0;
  let redirectBody = "";
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    getCount += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(
        getCount === 1 ? "READY" : "WAITING_LINE",
        getCount === 1 ? {} : { can_redirect: true },
      )),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 204, body: "" });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    redirectBody = route.request().postData() ?? "";
    await route.fulfill({
      status: 303,
      headers: { Location: "/line/account-link" },
      body: "",
    });
  });

  await page.goto("/line/account-link");
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect.poll(() => redirectCount).toBe(1);
  await expect(page.getByRole("heading", { name: "等待 LINE 回報連結結果" })).toBeVisible();
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_REDIRECT_READBACK:${FLOW_ID}`);
  await page.reload();
  await expect(page.getByRole("heading", { name: "等待 LINE 回報連結結果" })).toBeVisible();
  await page.waitForTimeout(200);
  expect(redirectCount).toBe(1);
  expect(confirmCount).toBe(1);
  expect(getCount).toBeGreaterThanOrEqual(3);
  expect(redirectBody).toBe(`intent=redirect&flow_id=${FLOW_ID}`);
});

test("V2 redirect readback survives 401, OIDC return, and foreground without a second POST", async ({ page }) => {
  await seedV2Flow(page);
  const oidc = await installOidcMock(page, { includeIssuer: true });
  let getCount = 0;
  let confirmCount = 0;
  let redirectCount = 0;
  let deleteCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      deleteCount += 1;
      await route.fulfill({ status: 500, body: "" });
      return;
    }
    getCount += 1;
    if (getCount === 3) {
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: { code: "AUTHENTICATION_REQUIRED" } }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(
        getCount === 1 ? "READY" : "WAITING_LINE",
        getCount === 1 ? {} : { can_redirect: true },
      )),
    });
  });
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    confirmCount += 1;
    await route.fulfill({ status: 204, body: "" });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.fulfill({
      status: 303,
      headers: { Location: "/line/account-link" },
      body: "",
    });
  });

  await page.goto("/line/account-link");
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();
  await expect.poll(() => redirectCount).toBe(1);
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  await expect(page.getByRole("button", { name: /確認並返回 LINE|取消/u })).toHaveCount(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_REDIRECT_READBACK:${FLOW_ID}`);
  await page.getByRole("button", { name: /使用公司帳號繼續/u }).click({ noWaitAfter: true });
  await expect(page.getByRole("heading", { name: "等待 LINE 回報連結結果" })).toBeVisible();
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => getCount).toBeGreaterThanOrEqual(4);
  await page.waitForTimeout(100);

  expect(oidc.tokenCount).toBe(1);
  expect(confirmCount).toBe(1);
  expect(redirectCount).toBe(1);
  expect(deleteCount).toBe(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_REDIRECT_READBACK:${FLOW_ID}`);
});

test("V2 cancel entry point rejects a readback fence added after READY rendered", async ({ page }) => {
  await seedV2Flow(page);
  let deleteCount = 0;
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      deleteCount += 1;
      await route.fulfill({ status: 500, body: "" });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto("/line/account-link");
  await expect(page.getByRole("heading", { name: "確認連結 LINE 帳號" })).toBeVisible();
  await page.evaluate(
    ({ key, value }) => sessionStorage.setItem(key, value),
    { key: FLOW_READBACK_STORAGE_KEY, value: `V2_REDIRECT_READBACK:${FLOW_ID}` },
  );
  await page.getByRole("button", { name: /取\s*消/u }).click();

  await expect(page.getByRole("heading", { name: "連結結果仍無法確認" })).toBeVisible();
  expect(deleteCount).toBe(0);
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_READBACK_STORAGE_KEY))
    .toBe(`V2_REDIRECT_READBACK:${FLOW_ID}`);
});

test("V2 deadline uses the server-anchored monotonic clock when wall clock jumps", async ({ page }) => {
  await seedV2Flow(page);
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection("READY")),
    });
  });

  await page.goto("/line/account-link");
  const confirm = page.getByRole("button", { name: /確認並返回 LINE/u });
  await expect(confirm).toBeEnabled();

  await page.evaluate(() => {
    const original = Date.now();
    Date.now = () => original + (2 * 60 * 60 * 1_000);
  });
  await page.waitForTimeout(1_100);
  await expect(confirm).toBeEnabled();

  await page.evaluate(() => {
    const original = Date.now();
    Date.now = () => original - (4 * 60 * 60 * 1_000);
  });
  await page.waitForTimeout(1_100);
  await expect(confirm).toBeEnabled();
});

test("every V2 closed status has explicit Traditional Chinese readback copy", async ({ page }) => {
  await seedV2Flow(page);
  let status: Parameters<typeof v2Inspection>[0] = "ISSUING";
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(v2Inspection(status)),
    });
  });

  const states = [
    ["ISSUING", "正在建立 LINE 一次性連結"],
    ["WAITING_LINE", "等待 LINE 回報連結結果"],
    ["COMPLETED", "LINE 帳號連結已完成"],
    ["CANCELLED", "此次 LINE 帳號連結已取消"],
    ["EXPIRED", "確認期限已結束"],
    ["PROVIDER_REJECTED", "LINE 未建立連結"],
    ["UNKNOWN", "連結結果仍無法確認"],
    ["UNAVAILABLE", "目前無法驗證連結狀態"],
  ] as const;
  for (const [nextStatus, heading] of states) {
    status = nextStatus;
    await page.goto("/line/account-link");
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
  }
  await expect(page.getByText(/不會推測期限/u)).toBeVisible();
  await expect(page.locator("body")).not.toContainText("回到 LINE 重新開始");
});

test("ambiguous confirm transport performs one fixed redirect attempt and reaches local restart without ticket", async ({ page }) => {
  await seedOidcSession(page);
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => route.abort("connectionfailed"));
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    expect(route.request().postData()).toBe(`intent=redirect&flow_id=${FLOW_ID}`);
    await route.fulfill({
      status: 303,
      headers: { Location: "/line/account-link/result?status=restart" },
      body: "",
    });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  expect(redirectCount).toBe(1);
});

test("post-commit 409 performs the same single fixed redirect attempt", async ({ page }) => {
  await seedOidcSession(page);
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    await route.fulfill({
      status: 409,
      contentType: "application/json",
      body: JSON.stringify({
        detail: {
          code: "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
          message: "請重新開始 LINE 帳號連結。",
        },
      }),
    });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.fulfill({
      status: 303,
      headers: { Location: "/line/account-link/result?status=restart" },
      body: "",
    });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  expect(redirectCount).toBe(1);
});

test("ambiguous confirm still reaches LINE when a flow-matched redirect cookie was delivered", async ({ page, context }) => {
  await seedOidcSession(page);
  await context.addCookies([
    {
      name: `aibox-line-redirect-test-v1-${FLOW_ID}`,
      value: "opaque-test-ticket",
      domain: "127.0.0.1",
      path: "/api/v1/integrations/line/account-links",
      httpOnly: true,
      sameSite: "Strict",
      secure: false,
    },
  ]);
  let externalMethod = "";
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => route.abort("connectionfailed"));
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    expect(route.request().headers().cookie).toContain(`aibox-line-redirect-test-v1-${FLOW_ID}=`);
    await route.fulfill({
      status: 303,
      headers: {
        Location: "https://access.line.me/dialog/bot/accountLink?linkToken=test-link&nonce=test-nonce",
      },
      body: "",
    });
  });
  await page.route("https://access.line.me/**", async (route) => {
    externalMethod = route.request().method();
    await route.fulfill({ status: 200, contentType: "text/html", body: "<p>LINE linked</p>" });
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect.poll(() => externalMethod).toBe("GET");
});

test("known pre-commit 503 stays local and never creates redirect form", async ({ page }) => {
  await seedOidcSession(page);
  let redirectCount = 0;
  await page.route(`**${HANDOFF_PATH}`, fulfillBootstrapOrInspect);
  await page.route(`**${CONFIRM_PATH}`, async (route) => {
    await route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({
        detail: {
          code: "LINE_ACCOUNT_LINK_UNAVAILABLE",
          message: "LINE 帳號連結服務暫時無法使用。",
        },
      }),
    });
  });
  await page.route(`**${REDIRECT_PATH}`, async (route) => {
    redirectCount += 1;
    await route.abort();
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: /確認並返回 LINE/u }).click();

  await expect(page.getByRole("heading", { name: "暫時無法完成核對" })).toBeVisible();
  expect(redirectCount).toBe(0);
});

test("pre-confirm cancel clears only per-tab flow and presents fixed restart guidance", async ({ page }) => {
  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (route.request().method() === "DELETE") {
      expect(route.request().headers()["x-aibox-link-flow"]).toBe(FLOW_ID);
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    await fulfillBootstrapOrInspect(route);
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await page.getByRole("button", { name: "取消這次連結" }).click();

  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  expect(await page.evaluate((key) => window.sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBeNull();
});

test("callback query is scrubbed before a malformed issuer can trigger token exchange", async ({ page }) => {
  let tokenRequests = 0;
  await page.route("**/protocol/openid-connect/token", async (route) => {
    tokenRequests += 1;
    await route.abort();
  });
  await page.route("**/api/v1/health", async (route) => {
    await route.fulfill({ status: 503, contentType: "application/json", body: "{}" });
  });

  await page.goto(
    `/auth/callback?code=abc&state=def&iss=${encodeURIComponent("https://wrong.example/realms/aibox")}`,
  );

  await expect(page).toHaveURL(/\/$/u);
  expect(page.url()).not.toContain("code=");
  expect(page.url()).not.toContain("state=");
  expect(tokenRequests).toBe(0);
});

test("dedicated HTML paths carry the complete no-store/CSP/COOP set and root stays a negative control", async ({ request }) => {
  for (const path of ["/line/account-link", "/line/account-link/result?status=restart", "/auth/callback"] as const) {
    const response = await request.get(path);
    const headers = response.headers();
    expect(headers["cache-control"]).toBe("no-store");
    expect(headers["referrer-policy"]).toBe("same-origin");
    expect(headers["x-frame-options"]).toBe("DENY");
    expect(headers["x-content-type-options"]).toBe("nosniff");
    expect(headers["cross-origin-opener-policy"]).toBe("same-origin");
    expect(headers["content-security-policy"]).toContain("default-src 'none'");
    expect(headers["content-security-policy"]).toContain("script-src 'self'");
    expect(headers["content-security-policy"]).toContain("form-action 'self' https://access.line.me");
    expect(headers["content-security-policy"]).not.toContain("unsafe-eval");
    expect(headers["content-security-policy"]).not.toContain("ws:");
  }

  const root = await request.get("/");
  expect(root.headers()["content-security-policy"]).toBeUndefined();
  const trailingSlash = await request.get("/line/account-link/");
  expect(trailingSlash.headers()["content-security-policy"]).toBeUndefined();
});

test("dedicated CSP blocks inline code, eval, arbitrary connect, base, frame, and form targets", async ({ page, context }) => {
  const forbiddenRequests: string[] = [];
  await page.route("**/csp-eval-probe.js", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/javascript",
      body: [
        "window.__aiboxEvalBlocked = false;",
        "try {",
        "  globalThis.eval('window.__aiboxEvalExecuted = true');",
        "} catch {",
        "  window.__aiboxEvalBlocked = true;",
        "}",
      ].join("\n"),
    });
  });
  context.on("request", (request) => {
    if (
      request.url().includes("forbidden.example")
      || request.url().endsWith("/csp-frame-probe")
    ) {
      forbiddenRequests.push(request.url());
    }
  });
  await page.goto("/line/account-link/result?status=restart");
  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();

  await expect(
    page.addScriptTag({ content: "window.__aiboxInlineExecuted = true" }),
  ).rejects.toThrow();
  expect(await page.evaluate(() => (window as Window & { __aiboxInlineExecuted?: boolean }).__aiboxInlineExecuted)).toBeUndefined();

  await page.addScriptTag({ url: "/csp-eval-probe.js" });

  const enforcement = await page.evaluate(async () => {
    let connectBlocked = false;
    try {
      await fetch("https://forbidden.example/connect-probe");
    } catch {
      connectBlocked = true;
    }

    const originalBase = document.baseURI;
    const base = document.createElement("base");
    base.href = "https://forbidden.example/base/";
    document.head.append(base);

    const frame = document.createElement("iframe");
    frame.src = "/csp-frame-probe";
    document.body.append(frame);

    const form = document.createElement("form");
    form.method = "post";
    form.action = "https://forbidden.example/form-probe";
    form.target = "_blank";
    const submit = document.createElement("button");
    submit.type = "submit";
    submit.textContent = "CSP form probe";
    form.append(submit);
    document.body.append(form);

    await new Promise((resolve) => setTimeout(resolve, 100));
    return {
      evalBlocked: Boolean((window as Window & { __aiboxEvalBlocked?: boolean }).__aiboxEvalBlocked),
      connectBlocked,
      evalExecuted: Boolean((window as Window & { __aiboxEvalExecuted?: boolean }).__aiboxEvalExecuted),
      baseUnchanged: document.baseURI === originalBase,
    };
  });

  expect(enforcement).toEqual({
    evalBlocked: true,
    connectBlocked: true,
    evalExecuted: false,
    baseUnchanged: true,
  });
  const popupPromise = page.waitForEvent("popup", { timeout: 500 }).catch(() => null);
  await page.getByRole("button", { name: "CSP form probe" }).click();
  const popup = await popupPromise;
  if (popup !== null) {
    await popup.close();
  }
  expect(forbiddenRequests).toEqual([]);
  await expect(page).toHaveURL(/\/line\/account-link\/result\?status=restart$/u);
});

test("COOP isolates a dedicated confirmation tab from a cross-origin opener", async ({ page }) => {
  await page.route("https://foreign.example/opener", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "text/html",
      body: '<a target="_blank" href="http://127.0.0.1:4173/line/account-link/result?status=restart">open</a>',
    });
  });
  await page.goto("https://foreign.example/opener");

  const popupPromise = page.waitForEvent("popup");
  await page.getByRole("link", { name: "open" }).click();
  const popup = await popupPromise;
  await popup.waitForLoadState();

  expect(await popup.evaluate(() => window.opener === null)).toBe(true);
  await expect(popup.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
});

test("flow cookie stays on the narrow API path and SameSite Strict withholds cross-site navigation", async ({ page }) => {
  const cookieName = `aibox-line-handoff-test-v1-${FLOW_ID}`;
  let sameSiteAPICookie = "";
  let crossSiteNavigationCookie = "not-observed";
  let apiPhase: "bootstrap" | "same-site" | "cross-site" = "bootstrap";

  await page.route(`**${HANDOFF_PATH}`, async (route) => {
    if (apiPhase === "bootstrap") {
      apiPhase = "same-site";
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: {
          "Set-Cookie": `${cookieName}=opaque-browser-envelope; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=300`,
        },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }),
      });
      return;
    }
    const observedCookie = route.request().headers().cookie ?? "";
    if (apiPhase === "same-site") {
      sameSiteAPICookie = observedCookie;
    } else {
      crossSiteNavigationCookie = observedCookie;
    }
    await route.fulfill({
      status: 400,
      contentType: "application/json",
      body: JSON.stringify({ detail: { code: "TEST_DONE", message: "測試完成" } }),
    });
  });

  const nonAPIRequests: Array<{ url: string; cookie: string }> = [];
  page.on("request", (request) => {
    const pathname = new URL(request.url()).pathname;
    if (!pathname.startsWith("/api/")) {
      nonAPIRequests.push({ url: request.url(), cookie: request.headers().cookie ?? "" });
    }
  });

  await page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  await page.evaluate(async (path) => {
    await fetch(path, {
      credentials: "same-origin",
      headers: { "X-AIBox-Link-Flow": "A1234567890_B123456789" },
    });
  }, HANDOFF_PATH);
  expect(sameSiteAPICookie).toContain(`${cookieName}=`);

  await page.goto("/line/account-link/result?status=restart");
  expect(nonAPIRequests.some((request) => request.cookie.includes(cookieName))).toBe(false);

  apiPhase = "cross-site";
  await page.route("http://localhost:4173/foreign-cookie-origin", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "text/html",
      body: '<a href="http://127.0.0.1:4173/api/v1/integrations/line/account-links/handoff">navigate</a>',
    });
  });
  await page.goto("http://localhost:4173/foreign-cookie-origin");
  await page.getByRole("link", { name: "navigate" }).click();
  await expect.poll(() => crossSiteNavigationCookie).not.toBe("not-observed");
  expect(crossSiteNavigationCookie).not.toContain(cookieName);
});

test("two tabs keep independent HttpOnly flows when bootstrap and cancellation responses finish in reverse order", async ({ page, context }) => {
  const secondPage = await context.newPage();
  let releaseFirstBootstrap!: () => void;
  const firstBootstrapGate = new Promise<void>((resolve) => {
    releaseFirstBootstrap = resolve;
  });
  let releaseFirstCancel!: () => void;
  const firstCancelGate = new Promise<void>((resolve) => {
    releaseFirstCancel = resolve;
  });

  await context.route(`**${HANDOFF_PATH}`, async (route) => {
    const request = route.request();
    if (request.method() === "POST") {
      const payload = JSON.parse(request.postData() ?? "{}") as { handoff?: string };
      const first = payload.handoff === HANDOFF;
      if (first) {
        await firstBootstrapGate;
      }
      const flowId = first ? FLOW_ID : SECOND_FLOW_ID;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "Set-Cookie": flowCookie(flowId) },
        body: JSON.stringify({ status: "BOOTSTRAPPED", flow_id: flowId }),
      });
      return;
    }
    if (request.method() === "DELETE") {
      const flowId = request.headers()["x-aibox-link-flow"];
      expect([FLOW_ID, SECOND_FLOW_ID]).toContain(flowId);
      if (flowId === FLOW_ID) {
        await firstCancelGate;
      }
      await route.fulfill({
        status: 204,
        headers: {
          "Set-Cookie": `${flowCookieName(flowId!)}=; Path=/api/v1/integrations/line/account-links; HttpOnly; SameSite=Strict; Max-Age=0`,
        },
        body: "",
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }),
    });
  });

  const firstNavigation = page.goto(`/line/account-link#handoff=${HANDOFF}`);
  await secondPage.goto(`/line/account-link#handoff=${SECOND_HANDOFF}`);
  await expect(secondPage.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  let cookies = await context.cookies();
  expect(cookies.some(({ name }) => name === flowCookieName(SECOND_FLOW_ID))).toBe(true);
  expect(cookies.some(({ name }) => name === flowCookieName(FLOW_ID))).toBe(false);

  releaseFirstBootstrap();
  await firstNavigation;
  await expect(page.getByRole("heading", { name: "先確認你的公司帳號" })).toBeVisible();
  cookies = await context.cookies();
  expect(cookies.filter(({ name }) => [flowCookieName(FLOW_ID), flowCookieName(SECOND_FLOW_ID)].includes(name)))
    .toHaveLength(2);
  expect(await page.evaluate(() => document.cookie)).not.toContain("opaque-browser-envelope");
  expect(await secondPage.evaluate(() => document.cookie)).not.toContain("opaque-browser-envelope");
  expect(await page.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(FLOW_ID);
  expect(await secondPage.evaluate((key) => sessionStorage.getItem(key), FLOW_STORAGE_KEY)).toBe(SECOND_FLOW_ID);

  const firstCancel = page.getByRole("button", { name: "取消這次連結" }).click();
  await secondPage.getByRole("button", { name: "取消這次連結" }).click();
  await expect(secondPage.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  cookies = await context.cookies();
  expect(cookies.some(({ name }) => name === flowCookieName(FLOW_ID))).toBe(true);
  expect(cookies.some(({ name }) => name === flowCookieName(SECOND_FLOW_ID))).toBe(false);

  releaseFirstCancel();
  await firstCancel;
  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  cookies = await context.cookies();
  expect(cookies.some(({ name }) => name === flowCookieName(FLOW_ID))).toBe(false);
  expect(cookies.some(({ name }) => name === flowCookieName(SECOND_FLOW_ID))).toBe(false);
});

test("@caddy enforces callback referrer hygiene, COOP isolation, CSP denial, and Web-upstream cookie stripping", async ({ page, request, context }) => {
  test.skip(!process.env.AI_BOX_CADDY_BASE_URL, "Full Stack Smoke owns the Caddy-backed browser evidence");

  const caddyBaseUrl = process.env.AI_BOX_CADDY_BASE_URL!;
  const caddyUrl = new URL(caddyBaseUrl);
  const appOrigin = caddyUrl.origin;
  const canary = "aibox-line-handoff-test-v1-A1234567890_B123456789=opaque-canary";
  const pageResponse = await request.get("/line/account-link/result?status=restart", {
    headers: { Cookie: canary },
  });
  const headers = pageResponse.headers();
  expect(pageResponse.status()).toBe(200);
  expect(headers["cache-control"]).toBe("no-store");
  expect(headers["cross-origin-opener-policy"]).toBe("same-origin");
  expect(headers["content-security-policy"]).toContain("form-action 'self' https://access.line.me");
  expect(headers["x-aibox-test-web-cookie-present"]).toBe("false");
  expect(await pageResponse.text()).not.toContain("@react-refresh");

  const capabilityWithoutCookie = await request.get(
    "/api/v1/capabilities/line-account-link",
  );
  expect(capabilityWithoutCookie.status()).toBe(200);
  expect(await capabilityWithoutCookie.json()).toEqual({ status: "DISABLED_READY" });
  const capabilityWithCookie = await request.get(
    "/api/v1/capabilities/line-account-link",
    { headers: { Cookie: canary } },
  );
  expect(capabilityWithCookie.status()).toBe(400);

  await context.addCookies([
    {
      name: flowCookieName(FLOW_ID),
      value: "opaque-caddy-browser-envelope",
      domain: caddyUrl.hostname,
      path: "/api/v1/integrations/line/account-links",
      httpOnly: true,
      sameSite: "Strict",
      secure: false,
    },
  ]);
  const callbackStateStorageKey = `oidc.${CADDY_CALLBACK_CANARY}`;
  await page.addInitScript(
    ({ callbackPath, stateStorageKey, stateId, authority, redirectUri }) => {
      if (window.location.pathname === callbackPath) {
        window.sessionStorage.setItem(stateStorageKey, JSON.stringify({
          id: stateId,
          created: Math.floor(Date.now() / 1_000),
          request_type: "si:r",
          authority,
          client_id: "ai-box-web",
          redirect_uri: redirectUri,
          scope: "openid profile email",
        }));
      }
    },
    {
      callbackPath: "/auth/callback",
      stateStorageKey: callbackStateStorageKey,
      stateId: CADDY_CALLBACK_CANARY,
      authority: OIDC_AUTHORITY,
      redirectUri: `${appOrigin}/auth/callback`,
    },
  );
  const callbackAssets: Array<{ url: string; cookie: string; referer: string }> = [];
  let callbackDocumentCookie = "";
  let callbackPhase = true;
  page.on("framenavigated", (frame) => {
    if (
      frame === page.mainFrame()
      && frame.url().startsWith(appOrigin)
      && new URL(frame.url()).pathname === "/"
    ) {
      callbackPhase = false;
    }
  });
  const callbackObserver = (browserRequest: Request) => {
    const url = new URL(browserRequest.url());
    if (url.pathname === "/auth/callback") {
      callbackDocumentCookie = browserRequest.headers().cookie ?? "";
      return;
    }
    if (
      callbackPhase
      && url.origin === appOrigin
      && ["script", "stylesheet"].includes(browserRequest.resourceType())
    ) {
      callbackAssets.push({
        url: browserRequest.url(),
        cookie: browserRequest.headers().cookie ?? "",
        referer: browserRequest.headers().referer ?? "",
      });
    }
  };
  page.on("request", callbackObserver);
  await page.goto(
    `/auth/callback?error=access_denied&state=${CADDY_CALLBACK_CANARY}&session_state=caddy-session&iss=${encodeURIComponent(OIDC_AUTHORITY)}`,
  );
  await expect(page).toHaveURL(/\/$/u);
  page.off("request", callbackObserver);
  expect(callbackDocumentCookie).not.toContain(flowCookieName(FLOW_ID));
  expect(callbackAssets.length).toBeGreaterThan(0);
  expect(callbackAssets.every(({ cookie }) => !cookie.includes(flowCookieName(FLOW_ID)))).toBe(true);
  // SECURITY.md (f63d373): dedicated pages use Referrer-Policy same-origin so the LINE form POST
  // carries an exact Origin for CSRF checks. Same-origin asset requests may therefore carry the
  // callback URL as Referer; it must never reach another origin. Tracked as a follow-up review.
  expect(callbackAssets.every(({ url }) => new URL(url).origin === appOrigin)).toBe(true);
  expect(
    callbackAssets.every(({ referer }) => referer === "" || new URL(referer).origin === appOrigin),
  ).toBe(true);
  expect(page.url()).not.toContain(CADDY_CALLBACK_CANARY);
  expect(
    await page.evaluate((key) => window.sessionStorage.getItem(key), callbackStateStorageKey),
  ).toBeNull();
  expect(await page.evaluate(() => document.cookie)).not.toContain(flowCookieName(FLOW_ID));

  await page.route("https://foreign.example/caddy-opener", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<a target="_blank" href="${appOrigin}/line/account-link/result?status=restart">open</a>`,
    });
  });
  await page.goto("https://foreign.example/caddy-opener");
  const popupPromise = page.waitForEvent("popup");
  await page.getByRole("link", { name: "open" }).click();
  const popup = await popupPromise;
  await popup.waitForLoadState();
  expect(await popup.evaluate(() => window.opener === null)).toBe(true);
  await expect(popup.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  await popup.close();

  await page.goto("/line/account-link/result?status=restart");
  await expect(page.getByRole("heading", { name: "請從 LINE 重新開始" })).toBeVisible();
  expect(await page.evaluate(() => window.getComputedStyle(document.body).display)).not.toBe("none");

  let caddyCspFormProbeCompleted = false;
  // CADDY_CSP_FORM_PROBE_START
  const forbiddenRequests: string[] = [];
  context.on("request", (browserRequest) => {
    if (
      browserRequest.url().includes("forbidden.example")
      || browserRequest.url().endsWith("/caddy-frame-probe")
    ) {
      forbiddenRequests.push(browserRequest.url());
    }
  });
  await expect(
    page.addScriptTag({ content: "window.__aiboxCaddyInlineExecuted = true" }),
  ).rejects.toThrow();
  await page.evaluate(() => {
    const frame = document.createElement("iframe");
    frame.src = "/caddy-frame-probe";
    document.body.append(frame);

    const form = document.createElement("form");
    form.method = "post";
    form.action = "https://forbidden.example/caddy-form-probe";
    form.target = "_blank";
    const submit = document.createElement("button");
    submit.type = "submit";
    submit.textContent = "Caddy CSP form probe";
    form.append(submit);
    document.body.append(form);
  });
  await page.waitForTimeout(100);
  expect(
    await page.evaluate(() => Boolean(
      (window as Window & { __aiboxCaddyInlineExecuted?: boolean }).__aiboxCaddyInlineExecuted,
    )),
  ).toBe(false);
  const caddyPopupPromise = page.waitForEvent("popup", { timeout: 500 }).catch(() => null);
  await page.getByRole("button", { name: "Caddy CSP form probe" }).click();
  const caddyPopup = await caddyPopupPromise;
  if (caddyPopup !== null) {
    await caddyPopup.close();
  }
  expect(forbiddenRequests).toEqual([]);
  await expect(page).toHaveURL(/\/line\/account-link\/result\?status=restart$/u);
  caddyCspFormProbeCompleted = true;
  // CADDY_CSP_FORM_PROBE_END
  expect(caddyCspFormProbeCompleted).toBe(true);
});
