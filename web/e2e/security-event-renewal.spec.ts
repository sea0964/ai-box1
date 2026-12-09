import { expect, test } from "@playwright/test";

// Same oidc-client-ts authorization-code/refresh-grant pattern as oidc-renewal.spec.ts.
test("passive renewal does not reread Security; explicit refresh uses latest bearer", async ({ page }) => {
  test.skip(process.env.VITE_PUBLIC_DEMO_MODE !== "true", "public bundle required");
  const authority = "http://localhost:8081/realms/aibox";
  const auth = `${authority}/protocol/openid-connect/auth`;
  const token = `${authority}/protocol/openid-connect/token`;
  const userinfo = `${authority}/protocol/openid-connect/userinfo`;
  const headers = { "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store" };
  const securityBearers: string[] = [];
  let authorizationCount = 0;
  let refreshCount = 0;
  let releaseRefresh!: () => void;
  const gate = new Promise<void>(resolve => { releaseRefresh = resolve; });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/api/v1/me") body = {
      user_id: "renewal-admin", display_name: "續期管理員", tenant_id: "tenant-a",
      membership_id: "member-a", membership_status: "ACTIVE", department_id: null,
      roles: ["TENANT_ADMIN"], identity_provider: "KEYCLOAK", authentication_assurance: "STANDARD",
    };
    if (path === "/api/v1/tenant") body = {tenant_id:"tenant-a", name:"測試企業", status:"ACTIVE"};
    if (path === "/api/v1/knowledge-bases/current") body = {knowledge_base_id:"kb-a",name:"知識庫",status:"ACTIVE"};
    if (path === "/api/v1/identity/line-link") body = {linked:false};
    if (path === "/api/v1/capabilities/line-account-link") body = {enabled:false};
    if (path === "/api/v1/admin/security/events") {
      securityBearers.push(route.request().headers().authorization ?? "");
      body = {events:[],has_more:false};
    }
    await route.fulfill({status:200,json:body});
  });
  await page.route(`${authority}/.well-known/openid-configuration`, route => route.fulfill({
    status:200,headers,json:{issuer:authority,authorization_endpoint:auth,token_endpoint:token,
      userinfo_endpoint:userinfo,jwks_uri:`${authority}/protocol/openid-connect/certs`},
  }));
  await page.route(`${auth}**`, async route => {
    authorizationCount++;
    const url = new URL(route.request().url());
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    const callback = new URL(url.searchParams.get("redirect_uri")!);
    callback.searchParams.set("code","synthetic-code");
    callback.searchParams.set("state",url.searchParams.get("state")!);
    await route.fulfill({status:302,headers:{Location:callback.href},body:""});
  });
  await page.route(token, async route => {
    const grant = new URLSearchParams(route.request().postData() ?? "");
    if (grant.get("grant_type") === "refresh_token") {
      refreshCount++;
      await gate;
      await route.fulfill({status:200,headers,json:{access_token:"access-b",refresh_token:"synthetic-refresh-b",
        token_type:"Bearer",expires_in:300,scope:"openid profile email"}});
    } else {
      expect(grant.get("grant_type")).toBe("authorization_code");
      const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
      const id = [encode({alg:"RS256",typ:"JWT"}),encode({iss:authority,aud:"ai-box-web",sub:"renewal-admin",
        iat:Math.floor(Date.now()/1000),exp:Math.floor(Date.now()/1000)+3600}),"test-signature"].join(".");
      await route.fulfill({status:200,headers,json:{access_token:"access-a",refresh_token:"synthetic-refresh-a",
        token_type:"Bearer",expires_in:63,scope:"openid profile email",id_token:id}});
    }
  });
  await page.route(userinfo, route => route.request().method() === "OPTIONS"
    ? route.fulfill({status:204,headers:{...headers,"Access-Control-Allow-Headers":"Authorization","Access-Control-Allow-Methods":"GET"},body:""})
    : route.fulfill({status:200,headers,json:{sub:"renewal-admin",preferred_username:"renewal-admin"}}));
  await page.goto("/");
  await page.getByRole("button",{name:"公司帳號登入"}).first().click();
  await page.getByRole("menuitem",{name:"安全事件"}).click();
  await expect(page.getByText("目前沒有權限拒絕紀錄",{exact:true})).toBeVisible();
  expect(securityBearers).toEqual(["Bearer access-a"]);
  await expect.poll(() => refreshCount,{timeout:10000}).toBe(1);
  await expect(page.getByText("正在延續登入狀態",{exact:true})).toBeVisible();
  releaseRefresh();
  await expect(page.getByText("正在延續登入狀態",{exact:true})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"重新讀取安全事件"})).toBeVisible();
  expect(authorizationCount).toBe(1);
  expect(securityBearers).toEqual(["Bearer access-a"]);
  await page.getByRole("button",{name:"重新讀取安全事件"}).click();
  await expect.poll(() => securityBearers).toEqual(["Bearer access-a","Bearer access-b"]);
  expect(authorizationCount).toBe(1);
});
