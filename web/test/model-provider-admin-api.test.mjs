import assert from "node:assert/strict";
import test from "node:test";

import {
  getModelProviderConfiguration,
  rebindModelProvider,
  updateModelProviderConfiguration,
  validateModelProvider,
} from "../src/api.ts";


test("model provider helpers use exact authenticated same-origin contracts", async (t) => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    calls.push({ input, init });
    if ((init.method ?? "GET") === "GET") {
      return new Response(JSON.stringify({
        provider: "OPENAI_COMPATIBLE",
        configured: true,
        base_url: "https://model.example.invalid/v1",
        model_name: "ai-box",
        context_size: 200000,
        max_output_tokens: 4096,
        api_key_configured: true,
        pending_change: false,
        runtime_status: "VALID",
        last_operation: "VALIDATE",
        last_error_code: null,
        last_validated_at: "2030-01-02T03:04:05Z",
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    return new Response(JSON.stringify({ status: "QUEUED", operation_id: "11111111-1111-4111-8111-111111111111" }), {
      status: 202,
      headers: { "Content-Type": "application/json" },
    });
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const status = await getModelProviderConfiguration("access-token");
  await updateModelProviderConfiguration({
    base_url: "https://model.example.invalid/v1",
    model_name: "ai-box",
    context_size: 200000,
    max_output_tokens: 4096,
    api_key: "provider-secret-sentinel",
  }, "access-token");
  await validateModelProvider("access-token");
  await rebindModelProvider("access-token");

  assert.equal(status.api_key_configured, true);
  assert.equal("api_key" in status, false);
  assert.deepEqual(calls.map(({ input, init }) => ({
    input,
    method: init.method ?? "GET",
    authorization: new Headers(init.headers).get("Authorization"),
    body: init.body,
  })), [
    {
      input: "/api/v1/admin/model-provider",
      method: "GET",
      authorization: "Bearer access-token",
      body: undefined,
    },
    {
      input: "/api/v1/admin/model-provider",
      method: "PUT",
      authorization: "Bearer access-token",
      body: JSON.stringify({
        base_url: "https://model.example.invalid/v1",
        model_name: "ai-box",
        context_size: 200000,
        max_output_tokens: 4096,
        api_key: "provider-secret-sentinel",
      }),
    },
    {
      input: "/api/v1/admin/model-provider/validate",
      method: "POST",
      authorization: "Bearer access-token",
      body: undefined,
    },
    {
      input: "/api/v1/admin/model-provider/rebind",
      method: "POST",
      authorization: "Bearer access-token",
      body: undefined,
    },
  ]);
});
