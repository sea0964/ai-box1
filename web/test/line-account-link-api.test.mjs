import assert from "node:assert/strict";
import test from "node:test";

import {
  APIError,
  bootstrapLineAccountLink,
  cancelLineAccountLink,
  confirmLineAccountLink,
  confirmRedirectDisposition,
  inspectLineAccountLink,
  readAPIError,
} from "../src/api.ts";

const FLOW_ID = "A1234567890_B123456789";

test("V3 confirmation accepts only exact named completion and keeps V1/V2 separate", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  let payload = { version: "V3", status: "COMPLETED", account_display_name: "測試允許帳號" };
  let status = 200;
  globalThis.fetch = async (_url, options) => {
    assert.equal(options.method, "POST");
    assert.equal(options.headers["X-AIBox-Link-Confirm"], "1");
    return new Response(status === 204 ? null : JSON.stringify(payload), { status });
  };
  assert.deepEqual(await confirmLineAccountLink(FLOW_ID, "access-token", "V3"), payload);
  for (const invalid of [
    { ...payload, extra: "forbidden" },
    { ...payload, version: "V2" },
    { ...payload, status: "READY" },
    { ...payload, account_display_name: "" },
    { ...payload, account_display_name: "   " },
    { ...payload, account_display_name: null },
  ]) {
    payload = invalid;
    await assert.rejects(confirmLineAccountLink(FLOW_ID, "access-token", "V3"), APIError);
  }
  payload = { version: "V3", status: "COMPLETED", account_display_name: "Original" };
  await assert.rejects(confirmLineAccountLink(FLOW_ID, "access-token", "V1"), APIError);
  status = 204;
  assert.equal(await confirmLineAccountLink(FLOW_ID, "access-token", "V2"), undefined);
  await assert.rejects(confirmLineAccountLink(FLOW_ID, "access-token", "V3"), APIError);
});

test("reads the bounded nested API error contract", async () => {
  const response = new Response(
    JSON.stringify({
      detail: {
        code: "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
        message: "請重新開始 LINE 帳號連結。",
      },
    }),
    {
      status: 409,
      headers: { "Content-Type": "application/json" },
    },
  );

  const error = await readAPIError(response);
  assert.ok(error instanceof APIError);
  assert.equal(error.status, 409);
  assert.equal(error.code, "LINE_ACCOUNT_LINK_RESTART_REQUIRED");
  assert.equal(error.message, "請重新開始 LINE 帳號連結。");
});

test("does not expose malformed or oversized server error material", async () => {
  const secret = "provider-secret-" + "x".repeat(5000);
  const response = new Response(JSON.stringify({ detail: { code: "bad code", message: secret } }), {
    status: 503,
    headers: { "Content-Type": "application/json" },
  });

  const error = await readAPIError(response);
  assert.equal(error.code, null);
  assert.equal(error.message, "AI Box request failed (503)");
  assert.equal(error.message.includes(secret), false);
});

test("only success, conflict, and ambiguous transport attempt the fixed redirect", () => {
  assert.equal(confirmRedirectDisposition({ kind: "response", status: 204 }), "submit");
  assert.equal(confirmRedirectDisposition({ kind: "response", status: 409 }), "submit");
  assert.equal(confirmRedirectDisposition({ kind: "network-error" }), "submit");

  for (const status of [400, 401, 403, 404, 408, 413, 429, 503]) {
    assert.equal(confirmRedirectDisposition({ kind: "response", status }), "stay");
  }

  for (const result of [
    { kind: "response", status: 204 },
    { kind: "response", status: 409 },
    { kind: "network-error" },
  ]) {
    assert.equal(confirmRedirectDisposition(result, "V2"), "inspect");
  }
});

test("strictly validates the exact V1 and reviewed V2 inspection matrix", async (t) => {
  const originalFetch = globalThis.fetch;
  let payload;
  globalThis.fetch = async () => new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const serverTime = "2030-01-02T03:04:05.123456Z";
  const deadline = "2030-01-02T04:04:05.654321Z";
  const rows = [
    ["UNAVAILABLE", "NONE", null, false, false, false],
    ["READY", "HUMAN", deadline, true, true, false],
    ["EXPIRED", "HUMAN", deadline, false, false, false],
    ["ISSUING", "RESULT_ACCESS", deadline, false, false, false],
    ["WAITING_LINE", "PROVIDER_COMPLETION", deadline, false, false, true],
    ["WAITING_LINE", "PROVIDER_COMPLETION", deadline, false, false, false],
    ["UNKNOWN", "RESULT_ACCESS", deadline, false, false, false],
    ["COMPLETED", "RESULT_ACCESS", deadline, false, false, false],
    ["CANCELLED", "RESULT_ACCESS", deadline, false, false, false],
    ["EXPIRED", "PROVIDER_COMPLETION", deadline, false, false, false],
    ["PROVIDER_REJECTED", "RESULT_ACCESS", deadline, false, false, false],
    ["UNAVAILABLE", "RESULT_ACCESS", deadline, false, false, false],
  ];
  for (const [status, deadlineKind, expiresAt, canConfirm, canCancel, canRedirect] of rows) {
    payload = {
      version: "V2",
      status,
      server_time: serverTime,
      deadline_kind: deadlineKind,
      expires_at: expiresAt,
      can_confirm: canConfirm,
      can_cancel: canCancel,
      can_redirect: canRedirect,
    };
    assert.deepEqual(
      await inspectLineAccountLink(FLOW_ID, "access-token"),
      payload,
    );
  }

  payload = { status: "READY", expires_at: "2030-01-02T03:04:05Z" };
  assert.deepEqual(await inspectLineAccountLink(FLOW_ID, "access-token"), payload);

  const validV2 = {
    version: "V2",
    status: "READY",
    server_time: serverTime,
    deadline_kind: "HUMAN",
    expires_at: deadline,
    can_confirm: true,
    can_cancel: true,
    can_redirect: false,
  };
  const invalid = [
    { ...validV2, extra: "forbidden" },
    Object.fromEntries(Object.entries(validV2).filter(([key]) => key !== "can_cancel")),
    { ...validV2, version: "V3" },
    { ...validV2, server_time: "2030-01-02T03:04:05Z" },
    { ...validV2, server_time: "2030-13-02T03:04:05.123456Z" },
    { ...validV2, can_confirm: false },
    { ...validV2, can_redirect: true },
    { ...validV2, expires_at: null },
    { status: "READY", expires_at: "2030-01-02T03:04:05Z", extra: false },
    { status: "UNKNOWN", expires_at: "2030-01-02T03:04:05Z" },
    { status: "READY", expires_at: "2030-01-02T03:04:05.000000Z" },
  ];
  for (const candidate of invalid) {
    payload = candidate;
    await assert.rejects(
      inspectLineAccountLink(FLOW_ID, "access-token"),
      (error) => error instanceof APIError
        && error.status === 502
        && error.message === "無法驗證伺服器回傳的 LINE 連結狀態。",
    );
  }
});

test("LINE helpers use only exact same-origin methods, paths, and headers", async (t) => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    calls.push({ input, init });
    const path = String(input);
    if (path.endsWith("/handoff") && init.method === "POST") {
      return new Response(JSON.stringify({ status: "BOOTSTRAPPED", flow_id: FLOW_ID }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (path.endsWith("/handoff") && init.method === "GET") {
      return new Response(JSON.stringify({ status: "READY", expires_at: "2030-01-02T03:04:05Z" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(null, { status: 204 });
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  await bootstrapLineAccountLink("lalh1.v1.A.B");
  await inspectLineAccountLink(FLOW_ID, "access-token");
  await cancelLineAccountLink(FLOW_ID);
  await confirmLineAccountLink(FLOW_ID, "access-token");

  assert.equal(calls.length, 4);
  assert.deepEqual(
    calls.map(({ input, init }) => ({
      input,
      method: init.method,
      credentials: init.credentials,
      headers: init.headers,
      body: init.body,
    })),
    [
      {
        input: "/api/v1/integrations/line/account-links/handoff",
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ handoff: "lalh1.v1.A.B" }),
      },
      {
        input: "/api/v1/integrations/line/account-links/handoff",
        method: "GET",
        credentials: "same-origin",
        headers: {
          Authorization: "Bearer access-token",
          "X-AIBox-Link-Flow": FLOW_ID,
        },
        body: undefined,
      },
      {
        input: "/api/v1/integrations/line/account-links/handoff",
        method: "DELETE",
        credentials: "same-origin",
        headers: { "X-AIBox-Link-Flow": FLOW_ID },
        body: undefined,
      },
      {
        input: "/api/v1/integrations/line/account-links/confirm",
        method: "POST",
        credentials: "same-origin",
        headers: {
          Authorization: "Bearer access-token",
          "X-AIBox-Link-Flow": FLOW_ID,
          "X-AIBox-Link-Confirm": "1",
        },
        body: undefined,
      },
    ],
  );
});
