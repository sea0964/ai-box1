import assert from "node:assert/strict";
import test from "node:test";

import {
  deleteManualUploadDocument,
  getConversationMessages,
  getCurrentKnowledgeBase,
  getDocumentVersionStatus,
  queryKnowledgeBase,
  uploadDocument,
  uploadDocumentVersion,
} from "../src/api.ts";


test("manual upload helpers preserve authenticated product contracts", async (t) => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    calls.push({ input, init });
    const method = init.method ?? "GET";
    if (input === "/api/v1/knowledge-bases/current") {
      return Response.json({
        knowledge_base_id: "kb-1",
        name: "Enterprise Knowledge",
        status: "ACTIVE",
      });
    }
    if (String(input).includes("/messages")) {
      return Response.json({ conversation_id: "conv-1", messages: [], has_more: false, next_after_ordinal: null });
    }
    if (input === "/api/v1/chat/query") {
      return Response.json({
        conversation_id: "conv-1",
        message_id: "message-1",
        answer_status: "ANSWERED",
        content: "答案",
        citations: [],
        trace_id: "trace-1",
      });
    }
    if (method === "DELETE") {
      return Response.json({ document_id: "doc-1", status: "DELETING" }, { status: 202 });
    }
    if (method === "POST") {
      return Response.json({
        document_id: "doc-1",
        document_version_id: "version-1",
        uploaded_file_id: "file-1",
        original_filename: "handbook.pdf",
        mime_type: "application/pdf",
        size_bytes: 12,
        sha256: "a".repeat(64),
        status: "PROCESSING",
      }, { status: 201 });
    }
    return Response.json({
      document_id: "doc-1",
      document_version_id: "version-1",
      version_number: 1,
      title: "Handbook",
      status: "READY",
      is_active: true,
      created_at: "2030-01-02T03:04:05Z",
      active_from: "2030-01-02T03:05:05Z",
      failure_category: null,
      message: "Ready",
    });
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const file = new File(["demo"], "handbook.pdf", { type: "application/pdf" });
  await getCurrentKnowledgeBase("access-token");
  await uploadDocument("kb-1", file, "Handbook", "access-token");
  await uploadDocumentVersion("kb-1", "doc-1", file, "access-token");
  await getDocumentVersionStatus("kb-1", "doc-1", "version-1", "access-token");
  await queryKnowledgeBase("kb-1", "問題", null, "access-token");
  await getConversationMessages("conv-1", "access-token");
  await deleteManualUploadDocument("kb-1", "doc-1", "access-token");

  assert.deepEqual(calls.map(({ input, init }) => ({
    input,
    method: init.method ?? "GET",
    authorization: new Headers(init.headers).get("Authorization"),
    contentType: new Headers(init.headers).get("Content-Type"),
    isFormData: init.body instanceof FormData,
  })), [
    { input: "/api/v1/knowledge-bases/current", method: "GET", authorization: "Bearer access-token", contentType: null, isFormData: false },
    { input: "/api/v1/knowledge-bases/kb-1/documents/uploads", method: "POST", authorization: "Bearer access-token", contentType: null, isFormData: true },
    { input: "/api/v1/knowledge-bases/kb-1/documents/doc-1/versions/uploads", method: "POST", authorization: "Bearer access-token", contentType: null, isFormData: true },
    { input: "/api/v1/knowledge-bases/kb-1/documents/doc-1/versions/version-1", method: "GET", authorization: "Bearer access-token", contentType: null, isFormData: false },
    { input: "/api/v1/chat/query", method: "POST", authorization: "Bearer access-token", contentType: "application/json", isFormData: false },
    { input: "/api/v1/conversations/conv-1/messages?after_ordinal=0&limit=50", method: "GET", authorization: "Bearer access-token", contentType: null, isFormData: false },
    { input: "/api/v1/knowledge-bases/kb-1/documents/doc-1", method: "DELETE", authorization: "Bearer access-token", contentType: null, isFormData: false },
  ]);

  const initialBody = calls[1].init.body;
  assert.equal(initialBody.get("file"), file);
  assert.equal(initialBody.get("title"), "Handbook");
  assert.equal(calls[2].init.body.get("file"), file);
  assert.equal(calls[2].init.body.has("title"), false);
  assert.equal(calls[4].init.body, JSON.stringify({
    knowledge_base_id: "kb-1",
    question: "問題",
  }));
});


test("manual upload helpers surface bounded API errors", async (t) => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => Response.json({
    detail: { code: "permission_denied", message: "無權存取。" },
  }, { status: 403 });
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  await assert.rejects(
    getCurrentKnowledgeBase("access-token"),
    (error) => error.status === 403 && error.code === "permission_denied" && error.message === "無權存取。",
  );
});

test("delete preserves only the exact reauthentication challenge", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  const intent = "00000000-0000-0000-0000-000000000089";
  for (const [status, code, header, expected] of [
    [403, "document_cleanup_reauth_required", intent, intent],
    [403, "permission_denied", intent, null],
    [404, "document_cleanup_reauth_required", intent, null],
    [403, "document_cleanup_reauth_required", "not-a-uuid", null],
    [403, "document_cleanup_reauth_required", null, null],
  ]) {
    globalThis.fetch = async () => Response.json({ detail: { code, message: "provider detail" } }, {
      status, headers: header ? { "X-AIBox-Reauth-Intent": header } : {},
    });
    await assert.rejects(deleteManualUploadDocument("kb", "doc", "token"), error => {
      assert.equal(error.status, status);
      assert.equal(error.reauthIntent, expected);
      assert.notEqual(error.message, "provider detail");
      if (expected) assert.equal(error.code, "document_cleanup_reauth_required");
      return true;
    });
  }
});

test("delete confirmation sends intent with fresh bearer and no body", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  let calls = 0;
  const intent = "00000000-0000-0000-0000-000000000089";
  globalThis.fetch = async (url, init) => {
    calls += 1;
    assert.equal(url, "/api/v1/knowledge-bases/kb/documents/doc");
    assert.equal(init.method, "DELETE");
    assert.equal(new Headers(init.headers).get("Authorization"), "Bearer fresh-token");
    assert.equal(new Headers(init.headers).get("X-AIBox-Reauth-Intent"), intent);
    assert.equal(init.body, undefined);
    return Response.json({ document_id: "doc", status: "DELETING" }, { status: 202 });
  };
  await deleteManualUploadDocument("kb", "doc", "fresh-token", intent);
  await assert.rejects(deleteManualUploadDocument("kb", "doc", "fresh-token", "bad"));
  assert.equal(calls, 1);
});
