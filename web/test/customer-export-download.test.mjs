import assert from "node:assert/strict";
import test from "node:test";

import {
  APIError,
  deliverArtifactDownload,
  downloadCustomerDataExport,
  downloadUsageEvidence,
} from "../src/api.ts";

const TOKEN = "unit-test-token";
const INTENT = "00000000-0000-4000-8000-000000000079";

test("customer export recognizes only an exact safe reauthentication challenge", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(
    JSON.stringify({ detail: "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" }),
    { status: 403, headers: { "X-AIBox-Reauth-Intent": INTENT } },
  );
  try {
    await assert.rejects(downloadCustomerDataExport(TOKEN), (error) => {
      assert.equal(error.code, "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED");
      assert.equal(error.reauthIntent, INTENT);
      assert.equal(error.message, "請重新登入以確認這次客戶資料匯出。");
      return true;
    });
  } finally { globalThis.fetch = originalFetch; }
});

test("confirmed customer export includes only exact intent header and no request body", async () => {
  const originalFetch = globalThis.fetch;
  let seen;
  globalThis.fetch = async (_path, init) => {
    seen = init;
    return response(new Uint8Array([1]));
  };
  try {
    await downloadCustomerDataExport(TOKEN, undefined, INTENT);
    assert.equal(new Headers(seen.headers).get("X-AIBox-Reauth-Intent"), INTENT);
    assert.equal(seen.body, undefined);
  } finally { globalThis.fetch = originalFetch; }
});

test("invalid intent or unrelated Usage Evidence cannot trigger export reauthentication", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(
    JSON.stringify({ detail: "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" }),
    { status: 403, headers: { "X-AIBox-Reauth-Intent": "untrusted-not-uuid" } },
  );
  try {
    await assert.rejects(downloadCustomerDataExport(TOKEN), (error) => {
      assert.equal(error.code, null);
      assert.equal(error.message, "你沒有產生此項資料的管理權限。");
      return true;
    });
    globalThis.fetch = async () => new Response(
      JSON.stringify({ detail: "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" }),
      { status: 403, headers: { "X-AIBox-Reauth-Intent": INTENT } },
    );
    await assert.rejects(downloadUsageEvidence("2028-01-01", "2028-02-01", TOKEN),
      (error) => error.code === null);
  } finally { globalThis.fetch = originalFetch; }
});

function response(bytes, { contentType, filename, status = 200 } = {}) {
  return new Response(bytes, {
    status,
    headers: {
      "Content-Type": contentType ?? "application/zip",
      "Content-Disposition": `attachment; filename="${filename ?? "aibox-customer-data-export-v1.zip"}"`,
      "Content-Length": String(bytes.byteLength),
    },
  });
}

test("customer export sends one authenticated POST and returns bounded download metadata", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init });
    return response(new Uint8Array([1, 2, 3]));
  };
  try {
    const artifact = await downloadCustomerDataExport(TOKEN);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, "/api/v1/admin/exports/customer-data");
    assert.equal(calls[0].init.method, "POST");
    assert.equal(new Headers(calls[0].init.headers).get("Authorization"), `Bearer ${TOKEN}`);
    assert.equal(calls[0].init.body, undefined);
    assert.equal(artifact.filename, "aibox-customer-data-export-v1.zip");
    assert.equal(artifact.mediaType, "application/zip");
    assert.match(artifact.sha256, /^[0-9a-f]{64}$/u);
    assert.deepEqual([...artifact.bytes], [1, 2, 3]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("usage evidence preserves exact UTC period query without a request body", async () => {
  const originalFetch = globalThis.fetch;
  let call;
  globalThis.fetch = async (path, init) => {
    call = { path, init };
    return response(new TextEncoder().encode("{}"), {
      contentType: "application/json",
      filename: "aibox-usage-evidence-v1.json",
    });
  };
  try {
    const artifact = await downloadUsageEvidence(
      "2026-09-01T00:00:00.000Z",
      "2026-09-02T00:00:00.000Z",
      TOKEN,
    );
    const url = new URL(call.path, "https://ai-box.invalid");
    assert.equal(url.pathname, "/api/v1/admin/reports/usage-evidence");
    assert.equal(url.searchParams.get("period_start"), "2026-09-01T00:00:00.000Z");
    assert.equal(url.searchParams.get("period_end"), "2026-09-02T00:00:00.000Z");
    assert.equal(call.init.method, "POST");
    assert.equal(call.init.body, undefined);
    assert.equal(artifact.filename, "aibox-usage-evidence-v1.json");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("artifact errors are fixed and never expose a raw response body", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => {
    calls += 1;
    return new Response('{"detail":"customer-secret-must-not-render"}', {
      status: 403,
      headers: { "Content-Type": "application/json" },
    });
  };
  try {
    await assert.rejects(
      downloadCustomerDataExport(TOKEN),
      (error) => {
        assert.ok(error instanceof APIError);
        assert.equal(error.status, 403);
        assert.equal(error.message, "你沒有產生此項資料的管理權限。");
        assert.equal(error.message.includes("customer-secret"), false);
        return true;
      },
    );
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("artifact response requires exact media type, filename, and an unencoded complete length", async () => {
  const originalFetch = globalThis.fetch;
  const invalid = [
    response(new Uint8Array([1]), { contentType: "text/html" }),
    response(new Uint8Array([1]), { filename: "wrong.zip" }),
    new Response(new Uint8Array([1]), {
      status: 200,
      headers: {
        "Content-Type": "application/zip",
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Length": "2",
      },
    }),
  ];
  try {
    for (const candidate of invalid) {
      globalThis.fetch = async () => candidate;
      await assert.rejects(downloadCustomerDataExport(TOKEN), /下載檔案驗證失敗/u);
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("artifact response accepts browser-decoded bytes when length is absent or describes encoded transfer", async () => {
  const originalFetch = globalThis.fetch;
  const candidates = [
    new Response(new Uint8Array([1, 2, 3]), {
      status: 200,
      headers: {
        "Content-Type": "application/zip",
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
      },
    }),
    new Response(new Uint8Array([1, 2, 3]), {
      status: 200,
      headers: {
        "Content-Type": "application/zip",
        "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
        "Content-Encoding": "gzip",
        "Content-Length": "2",
      },
    }),
  ];
  try {
    for (const candidate of candidates) {
      globalThis.fetch = async () => candidate;
      const artifact = await downloadCustomerDataExport(TOKEN);
      assert.deepEqual([...artifact.bytes], [1, 2, 3]);
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("transport and body-read failures remain untrusted exceptions without retry", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  try {
    globalThis.fetch = async () => {
      calls += 1;
      throw new Error("network-customer-secret-sentinel");
    };
    await assert.rejects(
      downloadCustomerDataExport(TOKEN),
      /network-customer-secret-sentinel/u,
    );
    assert.equal(calls, 1);

    globalThis.fetch = async () => {
      calls += 1;
      return {
        ok: true,
        status: 200,
        headers: new Headers({
          "Content-Type": "application/zip",
          "Content-Disposition": 'attachment; filename="aibox-customer-data-export-v1.zip"',
          "Content-Length": "10",
        }),
        arrayBuffer: async () => {
          throw new Error("body-customer-secret-sentinel");
        },
      };
    };
    await assert.rejects(
      downloadCustomerDataExport(TOKEN),
      /body-customer-secret-sentinel/u,
    );
    assert.equal(calls, 2);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("browser delivery preserves exact bytes and revokes the short-lived object URL", async () => {
  const events = [];
  let deliveredBlob;
  const artifact = {
    bytes: new Uint8Array([1, 2, 3]),
    filename: "artifact.zip",
    mediaType: "application/zip",
    sha256: "a".repeat(64),
  };
  deliverArtifactDownload(artifact, {
    createObjectURL(blob) {
      deliveredBlob = blob;
      events.push(["create", blob.type, blob.size]);
      return "blob:temporary";
    },
    clickDownload(url, filename) {
      events.push(["click", url, filename]);
    },
    revokeObjectURL(url) {
      events.push(["revoke", url]);
    },
  });
  assert.deepEqual(events, [
    ["create", "application/zip", 3],
    ["click", "blob:temporary", "artifact.zip"],
    ["revoke", "blob:temporary"],
  ]);
  assert.ok(deliveredBlob instanceof Blob);
  assert.deepEqual(
    [...new Uint8Array(await deliveredBlob.arrayBuffer())],
    [...artifact.bytes],
  );
});

test("browser delivery still revokes the object URL when the click fails", () => {
  let revoked = false;
  assert.throws(() => deliverArtifactDownload({
    bytes: new Uint8Array([1]),
    filename: "artifact.zip",
    mediaType: "application/zip",
    sha256: "b".repeat(64),
  }, {
    createObjectURL: () => "blob:temporary",
    clickDownload: () => {
      throw new Error("download blocked");
    },
    revokeObjectURL: () => {
      revoked = true;
    },
  }), /download blocked/u);
  assert.equal(revoked, true);
});
