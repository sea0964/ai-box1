import assert from "node:assert/strict";
import test from "node:test";
import { getSecurityEvents } from "../src/api.ts";

test("security view uses one tenant-free authenticated GET", async () => {
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init });
    return new Response(JSON.stringify({ events: [], has_more: false }), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
  };
  try {
    assert.deepEqual(await getSecurityEvents("synthetic-token"), { events: [], has_more: false });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, "/api/v1/admin/security/events?limit=50");
    assert.equal(calls[0].init.headers.get("Authorization"), "Bearer synthetic-token");
    assert.equal(calls[0].init.body, undefined);
  } finally { globalThis.fetch = original; }
});

test("security view does not convert forbidden responses into empty success", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => new Response(JSON.stringify({ detail: "無權限" }), {
    status: 403, headers: { "Content-Type": "application/json" },
  });
  try {
    await assert.rejects(() => getSecurityEvents("synthetic-token"), { status: 403 });
  } finally { globalThis.fetch = original; }
});
