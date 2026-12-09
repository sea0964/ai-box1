import { expect, test, type Page } from "@playwright/test";

const authority = process.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
const authorizationPath = `${authority}/protocol/openid-connect/auth`;

async function observeAuthorization(page: Page): Promise<{ requests: URL[] }> {
  const observation = { requests: [] as URL[] };
  await page.route(`${authority}/.well-known/openid-configuration`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { "Access-Control-Allow-Origin": "*" },
      body: JSON.stringify({
        issuer: authority,
        authorization_endpoint: authorizationPath,
        token_endpoint: `${authority}/protocol/openid-connect/token`,
        userinfo_endpoint: `${authority}/protocol/openid-connect/userinfo`,
        jwks_uri: `${authority}/protocol/openid-connect/certs`,
      }),
    });
  });
  await page.route(`${authorizationPath}**`, async (route) => {
    observation.requests.push(new URL(route.request().url()));
    await route.fulfill({ status: 200, contentType: "text/html", body: "<main>Keycloak login</main>" });
  });
  return observation;
}

test("signed-out user can explicitly choose a different company account", async ({ page }) => {
  const observation = await observeAuthorization(page);
  await page.goto("/");

  await page.getByRole("button", { name: "使用其他公司帳號登入" }).click();

  await expect.poll(() => observation.requests.length).toBe(1);
  expect(observation.requests[0].searchParams.get("prompt")).toBe("login");
  expect(observation.requests[0].searchParams.get("client_id")).toBe("ai-box-web");
});

test("ordinary company login remains silent-SSO eligible", async ({ page }) => {
  const observation = await observeAuthorization(page);
  await page.goto("/");

  await page.getByRole("button", { name: "開始登入" }).click();

  await expect.poll(() => observation.requests.length).toBe(1);
  expect(observation.requests[0].searchParams.has("prompt")).toBe(false);
});
