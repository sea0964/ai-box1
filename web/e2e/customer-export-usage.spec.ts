import { createHash } from "node:crypto";

import { expect, test, type Download, type Page } from "@playwright/test";

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";
const authority = process.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
const tokenPath = `${authority}/protocol/openid-connect/token`;
const userinfoPath = `${authority}/protocol/openid-connect/userinfo`;

function deferred() {
  let resolve: () => void = () => undefined;
  const promise = new Promise<void>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

async function readDownloadedBytes(download: Download): Promise<Buffer> {
  const stream = await download.createReadStream();
  const chunks: Buffer[] = [];
  for await (const chunk of stream) chunks.push(Buffer.from(chunk));
  return Buffer.concat(chunks);
}

function sha256(value: Uint8Array): string {
  return createHash("sha256").update(value).digest("hex");
}

async function seedOidcSession(page: Page) {
  const authority = process.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
  await page.addInitScript(
    ({ storageKey, issuer }) => {
      if (window.localStorage.getItem("__aiboxE2eOidcSeeded") === "1") return;
      window.sessionStorage.setItem(storageKey, JSON.stringify({
        access_token: "artifact-admin-token",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: issuer,
          aud: "ai-box-web",
          sub: "artifact-admin",
          preferred_username: "artifact-admin",
        },
        expires_at: 4_102_444_800,
      }));
      window.localStorage.setItem("__aiboxE2eOidcSeeded", "1");
    },
    {
      storageKey: `oidc.user:${authority}:ai-box-web`,
      issuer: authority,
    },
  );
}

type MockIdentity = {
  user_id: string;
  tenant_id: string;
  membership_id: string;
  roles: string[];
};

const defaultIdentity: MockIdentity = {
  user_id: "00000000-0000-4000-8000-000000000011",
  tenant_id: "00000000-0000-4000-8000-000000000001",
  membership_id: "00000000-0000-4000-8000-000000000012",
  roles: ["TENANT_ADMIN"],
};

async function mockIdentity(
  page: Page,
  roles: string[],
  currentIdentity: () => MockIdentity = () => ({ ...defaultIdentity, roles }),
  bearerTokens: string[] = [],
) {
  await page.route("**/api/v1/me", (route) => {
    bearerTokens.push(route.request().headers().authorization ?? "");
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        user_id: currentIdentity().user_id,
        display_name: "匯出管理員",
        tenant_id: currentIdentity().tenant_id,
        membership_id: currentIdentity().membership_id,
        membership_status: "ACTIVE",
        department_id: null,
        roles: currentIdentity().roles,
        identity_provider: "KEYCLOAK",
        authentication_assurance: "STANDARD",
      }),
    });
  });
  await page.route("**/api/v1/tenant", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      tenant_id: currentIdentity().tenant_id,
      name: `匯出驗收企業 ${currentIdentity().tenant_id.slice(-2)}`,
      status: "ACTIVE",
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/current", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      knowledge_base_id: "00000000-0000-4000-8000-000000000013",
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

async function openExportWorkspace(page: Page) {
  await page.goto("/");
  await page.getByRole("menuitem", { name: "資料匯出" }).click();
  await expect.poll(() => new URL(page.url()).pathname).toBe("/");
  await expect(page.getByRole("heading", { name: "資料匯出", exact: true })).toBeVisible();
}

test("PM79 challenge preserves intent across fresh-login return but never auto-downloads", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  const intent = "00000000-0000-4000-8000-000000000079";
  const calls: Array<{ intent?: string; bearer?: string }> = [];
  let downloads = 0;
  page.on("download", () => { downloads += 1; });
  await page.route(`${authority}/.well-known/openid-configuration`, (route) => route.fulfill({
    status: 200, contentType: "application/json",
    headers: { "Access-Control-Allow-Origin": "*" },
    body: JSON.stringify({ issuer: authority,
      authorization_endpoint: `${authority}/protocol/openid-connect/auth`,
      token_endpoint: tokenPath, userinfo_endpoint: userinfoPath,
      jwks_uri: `${authority}/protocol/openid-connect/certs` }),
  }));
  await page.route(`${authority}/protocol/openid-connect/auth?*`, (route) => route.fulfill({
    status: 200, contentType: "text/html", body: "<h1>Isolated SSO boundary</h1>",
  }));
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    const headers = route.request().headers();
    calls.push({ intent: headers["x-aibox-reauth-intent"], bearer: headers.authorization });
    if (calls.length === 1) return route.fulfill({ status: 403,
      contentType: "application/json", headers: { "X-AIBox-Reauth-Intent": intent },
      body: JSON.stringify({ detail: "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" }) });
    return route.fulfill({ status: 200, contentType: "application/zip",
      headers: { "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"' },
      body: Buffer.from("isolated-test-artifact") });
  });
  await openExportWorkspace(page);
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page).toHaveURL(/protocol\/openid-connect\/auth\?/u, { timeout: 5000 });
  expect(new URL(page.url()).searchParams.get("prompt")).toBe("login");
  expect(calls).toHaveLength(1);
  expect(downloads).toBe(0);
  // Isolate the OIDC return boundary: no real IdP/provider is claimed here.
  await page.goto("/");
  await page.evaluate(({ issuer }) => {
    const key = `oidc.user:${issuer}:ai-box-web`;
    const user = JSON.parse(window.sessionStorage.getItem(key)!);
    user.access_token = "fresh-export-token";
    window.sessionStorage.setItem(key, JSON.stringify(user));
  }, { issuer: authority });
  await openExportWorkspace(page);
  await expect(page.getByText("已保留待匯出操作，請再次確認匯出。", { exact: true })).toBeVisible();
  expect(calls).toHaveLength(1);
  expect(downloads).toBe(0);
  const saved = page.waitForEvent("download");
  await page.getByRole("button", { name: "確認並下載客戶資料" }).click();
  await saved;
  expect(calls).toHaveLength(2);
  expect(calls[1]).toEqual({ intent, bearer: "Bearer fresh-export-token" });
  expect(downloads).toBe(1);
  expect(await page.evaluate(() => sessionStorage.getItem("aibox.customer-export.pending.v1"))).toBeNull();
});

test("PM79 identity change clears a pending export without automatic POST", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  let activeIdentity = { ...defaultIdentity };
  await mockIdentity(page, activeIdentity.roles, () => activeIdentity);
  await page.addInitScript(({ scope }) => {
    if (localStorage.getItem("__pm79PendingSeeded")) return;
    sessionStorage.setItem("aibox.customer-export.pending.v1", JSON.stringify({
      operation: "customer-data", identityScope: scope,
      intent: "00000000-0000-4000-8000-000000000079",
    }));
    localStorage.setItem("__pm79PendingSeeded", "1");
  }, { scope: `${defaultIdentity.user_id}:${defaultIdentity.tenant_id}:${defaultIdentity.membership_id}` });
  let posts = 0;
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    posts += 1;
    return route.fulfill({ status: 403, body: "{}" });
  });
  await openExportWorkspace(page);
  await expect(page.getByRole("button", { name: "確認並下載客戶資料" })).toBeVisible();
  expect(posts).toBe(0);
  activeIdentity = { ...activeIdentity, user_id: "00000000-0000-4000-8000-000000000021",
    tenant_id: "00000000-0000-4000-8000-000000000002",
    membership_id: "00000000-0000-4000-8000-000000000022" };
  await page.getByRole("button", { name: "重新整理工作空間" }).click();
  await expect(page.getByRole("button", { name: "產生並下載客戶資料" })).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("aibox.customer-export.pending.v1"))).toBeNull();
  expect(posts).toBe(0);
});

for (const revoke of ["role-loss", "logout"] as const) {
  test(`PM79 persisted pending is cleared on ${revoke} and never returns`, async ({ page }) => {
    test.skip(!publicDemoMode, "requires the public demo bundle");
    await seedOidcSession(page);
    let identity = { ...defaultIdentity };
    await mockIdentity(page, identity.roles, () => identity);
    await page.addInitScript(({ scope }) => {
      if (localStorage.getItem("__pm79PendingSeeded")) return;
      sessionStorage.setItem("aibox.customer-export.pending.v1", JSON.stringify({
        operation: "customer-data", identityScope: scope,
        intent: "00000000-0000-4000-8000-000000000079",
      }));
      localStorage.setItem("__pm79PendingSeeded", "1");
    }, { scope: `${defaultIdentity.user_id}:${defaultIdentity.tenant_id}:${defaultIdentity.membership_id}` });
    let posts = 0;
    await page.route("**/api/v1/admin/exports/customer-data", route => {
      posts += 1;
      return route.fulfill({ status: 403, body: "{}" });
    });
    await openExportWorkspace(page);
    await expect(page.getByRole("button", { name: "確認並下載客戶資料" })).toBeVisible();
    if (revoke === "role-loss") {
      identity = { ...identity, roles: ["MEMBER"] };
      await page.getByRole("button", { name: "重新整理工作空間" }).click();
      await expect(page.getByRole("menuitem", { name: "資料匯出" })).toHaveCount(0);
    } else {
      await page.getByRole("button", { name: "登出本機 Session" }).click();
      await expect(page.getByRole("button", { name: "開始登入" })).toBeVisible();
    }
    expect(await page.evaluate(() => sessionStorage.getItem("aibox.customer-export.pending.v1"))).toBeNull();
    identity = { ...identity, roles: ["TENANT_ADMIN"] };
    if (revoke === "role-loss") {
      await page.getByRole("button", { name: "重新整理工作空間" }).click();
    } else {
      // Isolated IdP return, not a real login claim.
      await page.evaluate(({ issuer }) => {
        sessionStorage.setItem(`oidc.user:${issuer}:ai-box-web`, JSON.stringify({
          access_token: "returned-admin-token", token_type: "Bearer", scope: "openid profile email",
          profile: { iss: issuer, aud: "ai-box-web", sub: "artifact-admin" }, expires_at: 4_102_444_800,
        }));
      }, { issuer: authority });
      await page.reload();
    }
    await page.getByRole("menuitem", { name: "資料匯出" }).click();
    await expect(page.getByRole("button", { name: "產生並下載客戶資料" })).toBeVisible();
    expect(posts).toBe(0);
  });
}

test("Tenant Admin downloads both exact artifacts through one-request controls", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);

  const exportBytes = Buffer.from("UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==", "base64");
  const usageBytes = Buffer.from('{"format":"AI_BOX_USAGE_EVIDENCE"}');
  const requests: Array<{ method: string; path: string; authorization: string | undefined }> = [];
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    requests.push({
      method: route.request().method(),
      path: new URL(route.request().url()).pathname,
      authorization: route.request().headers().authorization,
    });
    return route.fulfill({
      status: 200,
      contentType: "application/zip",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": String(exportBytes.byteLength),
      },
      body: exportBytes,
    });
  });
  await page.route("**/api/v1/admin/reports/usage-evidence?*", (route) => {
    const url = new URL(route.request().url());
    requests.push({
      method: route.request().method(),
      path: `${url.pathname}?${url.searchParams.toString()}`,
      authorization: route.request().headers().authorization,
    });
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-usage-evidence-v1.json"',
        "Content-Length": String(usageBytes.byteLength),
      },
      body: usageBytes,
    });
  });

  await openExportWorkspace(page);
  const exportDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  const savedExport = await exportDownload;
  expect(savedExport.suggestedFilename()).toBe("aibox-customer-data-export-v1.zip");
  expect(await readDownloadedBytes(savedExport)).toEqual(exportBytes);
  await expect(page.getByText(/已交由瀏覽器下載/u)).toBeVisible();
  await expect(page.getByLabel("下載檔案 SHA-256")).toContainText(sha256(exportBytes));

  await page.getByLabel("使用期間開始時間").fill("2026-09-01T08:00");
  await page.getByLabel("使用期間結束時間").fill("2026-09-02T08:00");
  const expectedPeriod = await page.evaluate(() => ({
    start: new Date("2026-09-01T08:00").toISOString(),
    end: new Date("2026-09-02T08:00").toISOString(),
  }));
  const usageDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "產生並下載使用證據" }).click();
  const savedUsage = await usageDownload;
  expect(savedUsage.suggestedFilename()).toBe("aibox-usage-evidence-v1.json");
  expect(await readDownloadedBytes(savedUsage)).toEqual(usageBytes);
  await expect(page.getByLabel("下載檔案 SHA-256")).toContainText(sha256(usageBytes));

  expect(requests).toHaveLength(2);
  expect(requests[0]).toEqual({
    method: "POST",
    path: "/api/v1/admin/exports/customer-data",
    authorization: "Bearer artifact-admin-token",
  });
  const usageUrl = new URL(requests[1].path, "https://ai-box.invalid");
  expect(requests[1].method).toBe("POST");
  expect(requests[1].authorization).toBe("Bearer artifact-admin-token");
  expect(usageUrl.searchParams.get("period_start")).toBe(expectedPeriod.start);
  expect(usageUrl.searchParams.get("period_end")).toBe(expectedPeriod.end);
});

test("non-admin cannot discover the export surface", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["MEMBER"]);
  let artifactRequests = 0;
  await page.route("**/api/v1/admin/**", (route) => {
    artifactRequests += 1;
    return route.fulfill({ status: 403, body: "must not be rendered" });
  });

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "資料匯出" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /產生並下載/u })).toHaveCount(0);
  expect(artifactRequests).toBe(0);
});

test("failed export shows fixed copy without leaking the response body or retrying", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  let requests = 0;
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    requests += 1;
    return route.fulfill({
      status: 403,
      contentType: "application/json",
      body: JSON.stringify({ detail: "customer-secret-must-not-render" }),
    });
  });

  await openExportWorkspace(page);
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page.getByText("你沒有產生此項資料的管理權限。", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("customer-secret-must-not-render");
  expect(requests).toBe(1);
});

test("a repeated click while generation is in flight sends exactly one POST", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  let requests = 0;
  const bytes = Buffer.from("one-request-only");
  await page.route("**/api/v1/admin/exports/customer-data", async (route) => {
    requests += 1;
    await new Promise((resolve) => setTimeout(resolve, 150));
    await route.fulfill({
      status: 200,
      contentType: "application/zip",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": String(bytes.byteLength),
      },
      body: bytes,
    });
  });

  await openExportWorkspace(page);
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "產生並下載客戶資料" }).evaluate((button) => {
    (button as HTMLButtonElement).click();
    (button as HTMLButtonElement).click();
  });
  await download;
  await expect(page.getByText(/已交由瀏覽器下載/u)).toBeVisible();
  expect(requests).toBe(1);
});

test("same-token Product context change cancels and drops the old artifact", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  let identity = { ...defaultIdentity };
  await mockIdentity(page, identity.roles, () => identity);
  const newResponseGate = deferred();
  let requests = 0;
  const oldBytes = Buffer.from("must-not-cross-context");
  const newBytes = Buffer.from("new-context-artifact");
  await page.route("**/api/v1/admin/exports/customer-data", async (route) => {
    requests += 1;
    const requestNumber = requests;
    const bytes = requestNumber === 1 ? oldBytes : newBytes;
    if (requestNumber === 2) await newResponseGate.promise;
    await route.fulfill({
      status: 200,
      contentType: "application/zip",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": String(bytes.byteLength),
      },
      body: bytes,
    });
  });

  await openExportWorkspace(page);
  await page.evaluate(() => {
    const originalDigest = window.crypto.subtle.digest.bind(window.crypto.subtle);
    let releaseOldDigest = () => undefined;
    const oldDigestGate = new Promise<void>((resolve) => {
      releaseOldDigest = resolve;
    });
    const state = {
      calls: 0,
      oldEntered: false,
      oldSettled: false,
      releaseOldDigest,
    };
    Object.defineProperty(window, "__aiboxDigestRace", { value: state });
    window.crypto.subtle.digest = async (algorithm, data) => {
      state.calls += 1;
      const callNumber = state.calls;
      if (callNumber === 1) {
        state.oldEntered = true;
        await oldDigestGate;
      }
      const result = await originalDigest(algorithm, data);
      if (callNumber === 1) state.oldSettled = true;
      return result;
    };
  });
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => page.evaluate(() => (
    (window as Window & {
      __aiboxDigestRace?: { oldEntered: boolean };
    }).__aiboxDigestRace?.oldEntered
  ))).toBe(true);
  identity = {
    user_id: "00000000-0000-4000-8000-000000000021",
    tenant_id: "00000000-0000-4000-8000-000000000002",
    membership_id: "00000000-0000-4000-8000-000000000022",
    roles: ["TENANT_ADMIN"],
  };
  await page.getByRole("button", { name: "重新整理工作空間" }).click();
  await expect(page.getByText("匯出驗收企業 02", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "產生並下載客戶資料" })).toBeEnabled();
  const newDownload = page.waitForEvent("download");
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => requests).toBe(2);

  await page.evaluate(() => {
    (window as Window & {
      __aiboxDigestRace?: { releaseOldDigest: () => void };
    }).__aiboxDigestRace?.releaseOldDigest();
  });
  await expect.poll(() => page.evaluate(() => (
    (window as Window & {
      __aiboxDigestRace?: { oldSettled: boolean };
    }).__aiboxDigestRace?.oldSettled
  ))).toBe(true);
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
  const activeButton = page.getByRole("button", { name: "產生並下載客戶資料" });
  await expect(activeButton).toHaveClass(/ant-btn-loading/u);
  await activeButton.evaluate((button) => (button as HTMLButtonElement).click());
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
  expect(requests).toBe(2);
  await expect(page.getByText(/已交由瀏覽器下載/u)).toHaveCount(0);

  newResponseGate.resolve();
  const saved = await newDownload;
  expect(await readDownloadedBytes(saved)).toEqual(newBytes);
  await expect(page.getByRole("button", { name: "產生並下載客戶資料" })).toBeEnabled();
  await expect(page.getByLabel("下載檔案 SHA-256")).toContainText(sha256(newBytes));
  await expect(page.getByLabel("下載檔案 SHA-256")).not.toContainText(sha256(oldBytes));
  expect(requests).toBe(2);
});

test("access-token renewal cancels the old download without retry or stuck controls", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  const refreshGate = deferred();
  const identityBearers: string[] = [];
  await page.addInitScript(({ issuer }) => {
    window.sessionStorage.setItem(
      `oidc.user:${issuer}:ai-box-web`,
      JSON.stringify({
        access_token: "artifact-access-a",
        refresh_token: "artifact-refresh-a",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: issuer,
          aud: "ai-box-web",
          sub: "artifact-admin",
          preferred_username: "artifact-admin",
        },
        expires_at: Math.floor(Date.now() / 1_000) + 61,
      }),
    );
  }, { issuer: authority });
  await mockIdentity(page, ["TENANT_ADMIN"], undefined, identityBearers);
  const corsHeaders = {
    "Access-Control-Allow-Origin": "*",
    "Cache-Control": "no-store",
  };
  await page.route(`${authority}/.well-known/openid-configuration`, (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    headers: corsHeaders,
    body: JSON.stringify({
      issuer: authority,
      authorization_endpoint: `${authority}/protocol/openid-connect/auth`,
      token_endpoint: tokenPath,
      userinfo_endpoint: userinfoPath,
      jwks_uri: `${authority}/protocol/openid-connect/certs`,
    }),
  }));
  await page.route(tokenPath, async (route) => {
    expect(new URLSearchParams(route.request().postData() ?? "").get("grant_type")).toBe(
      "refresh_token",
    );
    await refreshGate.promise;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({
        access_token: "artifact-access-b",
        refresh_token: "artifact-refresh-b",
        token_type: "Bearer",
        expires_in: 300,
        scope: "openid profile email",
      }),
    });
  });
  await page.route(userinfoPath, (route) => {
    if (route.request().method() === "OPTIONS") {
      return route.fulfill({
        status: 204,
        headers: {
          ...corsHeaders,
          "Access-Control-Allow-Headers": "Authorization",
          "Access-Control-Allow-Methods": "GET",
        },
        body: "",
      });
    }
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: corsHeaders,
      body: JSON.stringify({ sub: "artifact-admin", preferred_username: "artifact-admin" }),
    });
  });

  const oldResponseGate = deferred();
  let requests = 0;
  let completed = 0;
  let downloads = 0;
  page.on("download", () => {
    downloads += 1;
  });
  await page.route("**/api/v1/admin/exports/customer-data", async (route) => {
    requests += 1;
    const bytes = Buffer.from("old-token-artifact");
    try {
      await oldResponseGate.promise;
      await route.fulfill({
        status: 200,
        contentType: "application/zip",
        headers: {
          "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
          "Content-Length": String(bytes.byteLength),
        },
        body: bytes,
      });
    } catch {
      // The access-token change intentionally aborts this request.
    } finally {
      completed += 1;
    }
  });

  await openExportWorkspace(page);
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => requests).toBe(1);
  await expect(page.getByText("正在延續登入狀態", { exact: true })).toBeVisible();
  refreshGate.resolve();
  await expect(page.getByText("正在延續登入狀態", { exact: true })).toHaveCount(0);
  await expect.poll(() => identityBearers.includes("Bearer artifact-access-b")).toBe(true);
  await expect(page.getByRole("button", { name: "產生並下載客戶資料" })).toBeEnabled();
  oldResponseGate.resolve();
  await expect.poll(() => completed).toBe(1);

  expect(requests).toBe(1);
  expect(downloads).toBe(0);
  await expect(page.getByText(/已交由瀏覽器下載/u)).toHaveCount(0);
  await expect(page.getByLabel("下載檔案 SHA-256")).toHaveCount(0);
});

test("unknown transport error uses fixed copy without leaking details or retrying", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  let requests = 0;
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    requests += 1;
    return route.abort("connectionrefused");
  });

  await openExportWorkspace(page);
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page.getByText("資料下載未完成，請稍後重新操作。", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("ERR_CONNECTION_REFUSED");
  expect(requests).toBe(1);
});

test("leaving the view, losing the admin role, and logout each cancel pending delivery", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  let identity = { ...defaultIdentity };
  await mockIdentity(page, identity.roles, () => identity);
  const gates = [deferred(), deferred(), deferred()];
  let requests = 0;
  let completed = 0;
  let downloads = 0;
  page.on("download", () => {
    downloads += 1;
  });
  await page.route("**/api/v1/admin/exports/customer-data", async (route) => {
    const requestNumber = requests;
    requests += 1;
    const bytes = Buffer.from(`cancelled-artifact-${requestNumber + 1}`);
    try {
      await gates[requestNumber].promise;
      await route.fulfill({
        status: 200,
        contentType: "application/zip",
        headers: {
          "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
          "Content-Length": String(bytes.byteLength),
        },
        body: bytes,
      });
    } catch {
      // Every scenario deliberately aborts before response delivery.
    } finally {
      completed += 1;
    }
  });

  await openExportWorkspace(page);
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => requests).toBe(1);
  await page.getByRole("menuitem", { name: "首頁" }).click();
  gates[0].resolve();
  await expect.poll(() => completed).toBe(1);
  expect(downloads).toBe(0);

  await page.getByRole("menuitem", { name: "資料匯出" }).click();
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => requests).toBe(2);
  identity = { ...identity, roles: ["MEMBER"] };
  await page.getByRole("button", { name: "重新整理工作空間" }).click();
  await expect(page.getByRole("menuitem", { name: "資料匯出" })).toHaveCount(0);
  gates[1].resolve();
  await expect.poll(() => completed).toBe(2);
  expect(downloads).toBe(0);

  identity = { ...identity, roles: ["TENANT_ADMIN"] };
  await page.getByRole("button", { name: "重新整理工作空間" }).click();
  await page.getByRole("menuitem", { name: "資料匯出" }).click();
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect.poll(() => requests).toBe(3);
  await page.getByRole("button", { name: "登出本機 Session" }).click();
  await expect(page.getByRole("button", { name: "開始登入" })).toBeVisible();
  gates[2].resolve();
  await expect.poll(() => completed).toBe(3);
  expect(downloads).toBe(0);
  expect(requests).toBe(3);
});

test("body-read and digest failures use fixed copy without leaking sentinels", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  const browserErrors: string[] = [];
  page.on("console", (message) => browserErrors.push(message.text()));
  page.on("pageerror", (error) => browserErrors.push(error.message));
  await openExportWorkspace(page);

  await page.evaluate(() => {
    const originalFetch = window.fetch.bind(window);
    Object.defineProperty(window, "__aiboxBodyReadRequests", { value: { count: 0 } });
    window.fetch = async (input, init) => {
      if (String(input).includes("/api/v1/admin/exports/customer-data")) {
        (window as Window & { __aiboxBodyReadRequests?: { count: number } })
          .__aiboxBodyReadRequests!.count += 1;
        return {
          ok: true,
          status: 200,
          headers: new Headers({
            "Content-Type": "application/zip",
            "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
            "Content-Length": "1",
          }),
          arrayBuffer: async () => {
            throw new Error("body-secret-sentinel");
          },
        } as Response;
      }
      return originalFetch(input, init);
    };
  });
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page.getByText("資料下載未完成，請稍後重新操作。", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("body-secret-sentinel");
  expect(await page.evaluate(() => (
    (window as Window & { __aiboxBodyReadRequests?: { count: number } })
      .__aiboxBodyReadRequests?.count
  ))).toBe(1);
  expect(browserErrors.join("\n")).not.toContain("body-secret-sentinel");

  await page.reload();
  await openExportWorkspace(page);
  let digestRequests = 0;
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    digestRequests += 1;
    return route.fulfill({
      status: 200,
      contentType: "application/zip",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": "1",
      },
      body: Buffer.from([1]),
    });
  });
  await page.evaluate(() => {
    window.crypto.subtle.digest = async () => {
      throw new Error("digest-secret-sentinel");
    };
  });
  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page.getByText("資料下載未完成，請稍後重新操作。", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("digest-secret-sentinel");
  expect(digestRequests).toBe(1);
  expect(browserErrors.join("\n")).not.toContain("digest-secret-sentinel");
});

test("download click failure uses fixed copy, never leaks, and revokes the object URL", async ({ page }) => {
  test.skip(!publicDemoMode, "requires the public demo bundle");
  await seedOidcSession(page);
  await mockIdentity(page, ["TENANT_ADMIN"]);
  const browserErrors: string[] = [];
  page.on("console", (message) => browserErrors.push(message.text()));
  page.on("pageerror", (error) => browserErrors.push(error.message));
  let requests = 0;
  await page.route("**/api/v1/admin/exports/customer-data", (route) => {
    requests += 1;
    return route.fulfill({
      status: 200,
      contentType: "application/zip",
      headers: {
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": "1",
      },
      body: Buffer.from([1]),
    });
  });
  await openExportWorkspace(page);
  await page.evaluate(() => {
    const revoked: string[] = [];
    Object.defineProperty(window, "__aiboxRevokedObjectUrls", { value: revoked });
    URL.createObjectURL = () => "blob:aibox-test";
    URL.revokeObjectURL = (url) => revoked.push(url);
    HTMLAnchorElement.prototype.click = () => {
      throw new Error("download-secret-sentinel");
    };
  });

  await page.getByRole("button", { name: "產生並下載客戶資料" }).click();
  await expect(page.getByText("資料下載未完成，請稍後重新操作。", { exact: true })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("download-secret-sentinel");
  expect(browserErrors.join("\n")).not.toContain("download-secret-sentinel");
  expect(requests).toBe(1);
  expect(await page.evaluate(() => (
    (window as Window & { __aiboxRevokedObjectUrls?: string[] }).__aiboxRevokedObjectUrls
  ))).toEqual(["blob:aibox-test"]);
});
