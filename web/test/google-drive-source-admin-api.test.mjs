import assert from "node:assert/strict";
import test from "node:test";

import {
  finalizeGoogleDriveOAuth,
  getGoogleDriveSourceStatus,
  startGoogleDriveOAuth,
  syncGoogleDriveSourceOnce,
} from "../src/api.ts";


test("Google Drive public control uses only exact authenticated server-derived paths", async (t) => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    calls.push({ input, init });
    const payload = (init.method ?? "GET") === "GET"
      ? {
          configured: true,
          source_id: "11111111-1111-4111-8111-111111111111",
          knowledge_base_id: "22222222-2222-4222-8222-222222222222",
          source_type: "GOOGLE_DRIVE",
          source_name: "Google Drive",
          selected_folder_id: "demo-folder-1",
          credential_configured: true,
          sync_status: "HEALTHY",
          freshness_status: "CURRENT",
          sync_generation: 4,
          last_successful_sync_at: "2026-09-11T01:02:03Z",
          last_error_code: null,
        }
      : { status: "QUEUED" };
    return new Response(JSON.stringify(payload), {
      status: (init.method ?? "GET") === "GET" ? 200 : 202,
      headers: { "Content-Type": "application/json" },
    });
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  const status = await getGoogleDriveSourceStatus("access-token");
  const queued = await syncGoogleDriveSourceOnce("access-token");

  assert.equal(status.sync_generation, 4);
  assert.equal(queued.status, "QUEUED");
  assert.equal("credential_ref" in status, false);
  assert.deepEqual(calls.map(({ input, init }) => ({
    input,
    method: init.method ?? "GET",
    authorization: new Headers(init.headers).get("Authorization"),
    body: init.body,
  })), [
    {
      input: "/api/v1/knowledge-sources/google-drive/status",
      method: "GET",
      authorization: "Bearer access-token",
      body: undefined,
    },
    {
      input: "/api/v1/knowledge-sources/google-drive/sync",
      method: "POST",
      authorization: "Bearer access-token",
      body: undefined,
    },
  ]);
});


test("Google Drive OAuth start/finalize expose no credential or Product selectors", async (t) => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    calls.push({ input, init });
    const body = input.endsWith("/start")
      ? { authorization_url: "https://accounts.google.com/o/oauth2/auth?state=safe" }
      : {
          configured: true,
          source_id: "11111111-1111-4111-8111-111111111111",
          knowledge_base_id: "22222222-2222-4222-8222-222222222222",
          source_type: "GOOGLE_DRIVE",
          source_name: "Google Drive",
          selected_folder_id: "demo-folder-1",
          credential_configured: true,
          sync_status: "NEVER_SYNCED",
          freshness_status: "UNKNOWN",
          sync_generation: 0,
          last_successful_sync_at: null,
          last_error_code: null,
        };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  const started = await startGoogleDriveOAuth("access-token", "demo-folder-1");
  const finalized = await finalizeGoogleDriveOAuth("access-token");
  assert.equal(started.authorization_url.startsWith("https://accounts.google.com/"), true);
  assert.equal(finalized.sync_status, "NEVER_SYNCED");
  assert.deepEqual(calls.map(({ input, init }) => ({
    input,
    method: init.method,
    authorization: new Headers(init.headers).get("Authorization"),
    body: init.body,
  })), [
    {
      input: "/api/v1/knowledge-sources/google-drive/oauth/start",
      method: "POST",
      authorization: "Bearer access-token",
      body: JSON.stringify({ selected_folder_id: "demo-folder-1" }),
    },
    {
      input: "/api/v1/knowledge-sources/google-drive/oauth/finalize",
      method: "POST",
      authorization: "Bearer access-token",
      body: undefined,
    },
  ]);
  const serialized = JSON.stringify(calls);
  for (const forbidden of ["credential_ref", "refresh_token", "tenant_id", "source_id", "change_cursor", "sync_generation"]) {
    assert.equal(serialized.includes(forbidden), false);
  }
});
