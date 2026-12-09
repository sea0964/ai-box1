import { expect, test, type Page } from "@playwright/test";

const publicDemoMode = process.env.VITE_PUBLIC_DEMO_MODE === "true";

const deletePendingKey = "aibox.manual-upload-delete.pending.v1";
const deleteIntent = "00000000-0000-4000-8000-000000000089";
const selectionKey = "aibox.manual-upload-selection.v1";
async function seedUploadSelection(page: Page, identityScope = "00000000-0000-0000-0000-000000000004:00000000-0000-0000-0000-000000000001:00000000-0000-0000-0000-000000000005") {
  await seedAuthenticatedTenant(page);
  await page.addInitScript(({ key, scope }) => {
    if (localStorage.getItem("__selectionSeeded")) return;
    sessionStorage.setItem(key, JSON.stringify({ operation: "manual-upload-selection", identityScope: scope,
      knowledgeBaseId: "00000000-0000-0000-0000-000000000010",
      documentId: "00000000-0000-0000-0000-000000000089",
      documentVersionId: "00000000-0000-0000-0000-000000000090" }));
    localStorage.setItem("__selectionSeeded", "1");
  }, { key: selectionKey, scope: identityScope });
}
for (const status of [404, 500]) {
  test(`selection resume ${status} hides delete and ${status === 404 ? "clears" : "retains"} IDs`, async ({ page }) => {
    await seedUploadSelection(page);
    let reads = 0;
    await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => {
      reads += 1; return route.fulfill({ status, contentType: "application/json", body: JSON.stringify({ detail: "Unavailable" }) });
    });
    await openKnowledgeWorkspace(page);
    await expect.poll(() => reads).toBe(1);
    if (status === 500) await expect(page.getByText("暫時無法恢復文件狀態，請重新整理後重試。", { exact: true })).toBeVisible();
    else await expect.poll(() => page.evaluate(key => sessionStorage.getItem(key), selectionKey)).toBeNull();
    await expect(page.getByRole("button", { name: /刪除文件/u })).toHaveCount(0);
    await expect(page.getByText("首次上傳文件", { exact: true })).toHaveCount(0);
    if (status === 500) expect(await page.evaluate(key => sessionStorage.getItem(key), selectionKey)).not.toBeNull();
  });
}
test("selection resume identity mismatch clears before document GET", async ({ page }) => {
  await seedUploadSelection(page, "00000000-0000-0000-0000-000000000006:00000000-0000-0000-0000-000000000001:00000000-0000-0000-0000-000000000007");
  let reads = 0;
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => { reads += 1; return route.fulfill({ status: 404, body: "{}" }); });
  await openKnowledgeWorkspace(page);
  await expect(page.getByLabel("文件標題")).toBeVisible();
  expect(await page.evaluate(key => sessionStorage.getItem(key), selectionKey)).toBeNull();
  expect(reads).toBe(0);
});
test("selection resume explicit logout clears retained IDs", async ({ page }) => {
  await seedUploadSelection(page);
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => route.fulfill({ status: 500, body: "{}" }));
  await openKnowledgeWorkspace(page);
  await expect(page.getByText("暫時無法恢復文件狀態，請重新整理後重試。", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "登出本機 Session", exact: true }).click();
  await expect.poll(() => page.evaluate(key => sessionStorage.getItem(key), selectionKey)).toBeNull();
});

test("selection resume late GET cannot overwrite a newly uploaded document", async ({ page }) => {
  await seedUploadSelection(page);
  let releaseOld!: () => void;
  const oldGate = new Promise<void>(resolve => { releaseOld = resolve; });
  let oldStarted = false;
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", async route => {
    const old = route.request().url().endsWith("00000000-0000-0000-0000-000000000090");
    if (old) { oldStarted = true; await oldGate; }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: old ? "00000000-0000-0000-0000-000000000089" : "00000000-0000-0000-0000-000000000092",
      document_version_id: old ? "00000000-0000-0000-0000-000000000090" : "00000000-0000-0000-0000-000000000093",
      version_number: 1, title: old ? "不得恢復的舊文件" : "新上傳文件", status: "READY", is_active: true,
      created_at: "2030-01-02T03:04:05Z", active_from: "2030-01-02T03:04:05Z", failure_category: null, message: "Ready" }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", route => route.fulfill({ status: 201,
    contentType: "application/json", body: JSON.stringify({ document_id: "00000000-0000-0000-0000-000000000092",
      document_version_id: "00000000-0000-0000-0000-000000000093", uploaded_file_id: "00000000-0000-0000-0000-000000000094",
      original_filename: "new.pdf", mime_type: "application/pdf", size_bytes: 4, sha256: "a".repeat(64), status: "PROCESSING" }) }));
  try {
    await openKnowledgeWorkspace(page);
    await expect.poll(() => oldStarted).toBe(true);
    await page.getByLabel("上傳文件").setInputFiles({ name: "new.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
    await page.getByRole("button", { name: "上傳並建立索引" }).click();
    await expect(page.getByRole("button", { name: /刪除文件/u })).toBeEnabled();
    const oldResponse = page.waitForResponse(response => response.url().endsWith("00000000-0000-0000-0000-000000000090"));
    releaseOld(); await oldResponse;
    await expect(page.getByText("新上傳文件", { exact: true })).toBeVisible();
    await expect(page.getByText("不得恢復的舊文件", { exact: true })).toHaveCount(0);
    const selected = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), selectionKey);
    expect(selected.documentId).toBe("00000000-0000-0000-0000-000000000092");
  } finally { releaseOld(); }
});

test("same-tab upload selection restores delete entry after reload with fresh authorized status", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  let uploads = 0;
  let deletes = 0;
  let statusReads = 0;
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", route => {
    uploads += 1;
    return route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090",
      uploaded_file_id: "00000000-0000-0000-0000-000000000091",
      original_filename: "reentry.pdf", mime_type: "application/pdf", size_bytes: 4,
      sha256: "a".repeat(64), status: "PROCESSING" }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => {
    statusReads += 1;
    expect(route.request().headers().authorization).toBe("Bearer demo-access-token");
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090", version_number: 1,
      title: statusReads === 1 ? "首次上傳文件" : "重新驗證的文件標題",
      status: "READY", is_active: true, created_at: "2030-01-02T03:04:05Z",
      active_from: "2030-01-02T03:04:05Z", failure_category: null, message: "Ready" }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes += 1;
    return route.fulfill({ status: 500, contentType: "application/json", body: "{}" });
  });
  await openKnowledgeWorkspace(page);
  await page.getByLabel("上傳文件").setInputFiles({ name: "reentry.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByRole("button", { name: /刪除文件/u })).toBeEnabled();
  expect(statusReads).toBe(1);
  await page.reload();
  if (publicDemoMode) await page.getByRole("menuitem", { name: "知識庫" }).click();
  await expect(page.getByRole("button", { name: /刪除文件/u })).toBeEnabled();
  await expect(page.getByText("重新驗證的文件標題", { exact: true })).toBeVisible();
  expect(statusReads).toBe(2);
  expect(uploads).toBe(1);
  expect(deletes).toBe(0);
  const selection = await page.evaluate(() => JSON.parse(sessionStorage.getItem("aibox.manual-upload-selection.v1")!));
  expect(Object.keys(selection).sort()).toEqual(["documentId", "documentVersionId", "identityScope", "knowledgeBaseId", "operation"]);
  expect(selection.operation).toBe("manual-upload-selection");
});

test("READY document can start a separate upload in the same tab without deleting the first", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  const firstDocumentId = "00000000-0000-0000-0000-000000000089";
  const secondDocumentId = "00000000-0000-0000-0000-000000000092";
  const firstVersionId = "00000000-0000-0000-0000-000000000090";
  const secondVersionId = "00000000-0000-0000-0000-000000000093";
  let uploads = 0;
  let deletes = 0;
  let queryConversationIds: Array<string | undefined> = [];
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", route => {
    uploads += 1;
    const second = uploads === 2;
    return route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({
      document_id: second ? secondDocumentId : firstDocumentId,
      document_version_id: second ? secondVersionId : firstVersionId,
      uploaded_file_id: second ? "00000000-0000-0000-0000-000000000094" : "00000000-0000-0000-0000-000000000091",
      original_filename: second ? "second.pdf" : "first.pdf",
      mime_type: "application/pdf", size_bytes: 4, sha256: "a".repeat(64), status: "PROCESSING",
    }) });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => {
    const second = route.request().url().includes(secondDocumentId);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: second ? secondDocumentId : firstDocumentId,
      document_version_id: second ? secondVersionId : firstVersionId,
      version_number: 1, title: second ? "第二份文件" : "第一份文件", status: "READY", is_active: true,
      created_at: "2030-01-02T03:04:05Z", active_from: "2030-01-02T03:04:05Z",
      failure_category: null, message: "Ready",
    }) });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes += 1;
    return route.fulfill({ status: 500, contentType: "application/json", body: "{}" });
  });
  await page.route("**/api/v1/chat/query", route => {
    const request = route.request().postDataJSON() as { conversation_id?: string };
    queryConversationIds.push(request.conversation_id);
    const second = uploads === 2;
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      conversation_id: second ? "conversation-b" : "conversation-a",
      message_id: second ? "answer-b" : "answer-a", answer_status: "ANSWERED",
      content: second ? "第二份文件的答覆。" : "第一份文件的答覆。", citations: [], trace_id: "trace",
    }) });
  });
  await page.route("**/api/v1/conversations/*/messages?**", route => {
    const second = route.request().url().includes("conversation-b");
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      conversation_id: second ? "conversation-b" : "conversation-a",
      messages: [{ message_id: second ? "answer-b" : "answer-a", ordinal: 2, role: "ASSISTANT",
        content: second ? "第二份文件的答覆。" : "第一份文件的答覆。",
        answer_status: "ANSWERED", trace_id: "trace", created_at: "2030-01-02T03:04:06Z", citations: [] }],
      next_cursor: null,
    }) });
  });

  await openKnowledgeWorkspace(page);
  await page.getByLabel("文件標題").fill("第一份文件");
  await page.getByLabel("上傳文件").setInputFiles({ name: "first.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByText("第一份文件", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "上傳下一份文件", exact: true })).toBeEnabled();
  await page.reload();
  if (publicDemoMode) await page.getByRole("menuitem", { name: "知識庫" }).click();
  await expect(page.getByText("第一份文件", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "上傳下一份文件", exact: true })).toBeEnabled();
  await page.getByLabel("問題").fill("第一份？");
  await page.getByRole("button", { name: "送出問題" }).click();
  await expect(page.getByText("第一份文件的答覆。", { exact: true })).toBeVisible();
  await page.getByLabel("問題").fill("未送出的舊草稿");

  await page.getByRole("button", { name: "上傳下一份文件", exact: true }).click();
  await expect(page.getByLabel("文件標題")).toHaveValue("");
  await expect(page.getByLabel("上傳文件")).toHaveValue("");
  await expect(page.getByLabel("問題")).toHaveValue("");
  await expect(page.getByText("第一份文件的答覆。", { exact: true })).toHaveCount(0);
  expect(await page.evaluate(key => sessionStorage.getItem(key), selectionKey)).toBeNull();
  expect(deletes).toBe(0);
  await page.reload();
  if (publicDemoMode) await page.getByRole("menuitem", { name: "知識庫" }).click();
  await expect(page.getByLabel("文件標題")).toHaveValue("");
  await expect(page.getByText("第一份文件", { exact: true })).toHaveCount(0);

  await page.getByLabel("文件標題").fill("第二份文件");
  await page.getByLabel("上傳文件").setInputFiles({ name: "second.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByText("第二份文件", { exact: true }).first()).toBeVisible();
  const selected = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), selectionKey);
  expect(selected.documentId).toBe(secondDocumentId);
  expect(selected.documentVersionId).toBe(secondVersionId);
  expect(secondDocumentId).not.toBe(firstDocumentId);
  await page.getByLabel("問題").fill("第二份？");
  await page.getByRole("button", { name: "送出問題" }).click();
  await expect(page.getByText("第二份文件的答覆。", { exact: true })).toBeVisible();
  expect(queryConversationIds).toEqual([undefined, undefined]);
  expect(uploads).toBe(2);
  expect(deletes).toBe(0);
  await page.reload();
  if (publicDemoMode) await page.getByRole("menuitem", { name: "知識庫" }).click();
  await expect(page.getByText("第二份文件", { exact: true }).first()).toBeVisible();
  expect((await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), selectionKey)).documentId).toBe(secondDocumentId);
});

test("READY next-document action stays unavailable during question and delete requests", async ({ page }) => {
  await seedUploadSelection(page);
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090",
      version_number: 1, title: "進行中操作的文件", status: "READY", is_active: true,
      created_at: "2030-01-02T03:04:05Z", active_from: "2030-01-02T03:04:05Z",
      failure_category: null, message: "Ready",
    }),
  }));
  let releaseQuestion!: () => void;
  const questionGate = new Promise<void>(resolve => { releaseQuestion = resolve; });
  let questionStarted!: () => void;
  const questionRequest = new Promise<void>(resolve => { questionStarted = resolve; });
  await page.route("**/api/v1/chat/query", async route => {
    questionStarted();
    await questionGate;
    await route.fulfill({ status: 500, contentType: "application/json", body: "{}" });
  });
  let releaseDelete!: () => void;
  const deleteGate = new Promise<void>(resolve => { releaseDelete = resolve; });
  let deleteStarted!: () => void;
  const deleteRequest = new Promise<void>(resolve => { deleteStarted = resolve; });
  await page.route("**/api/v1/knowledge-bases/*/documents/*", async route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deleteStarted();
    await deleteGate;
    return route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089", status: "DELETING",
    }) });
  });

  await openKnowledgeWorkspace(page);
  const next = page.getByRole("button", { name: "上傳下一份文件", exact: true });
  await expect(next).toBeEnabled();
  await page.getByLabel("問題").fill("忙碌時不可重設");
  await page.getByRole("button", { name: "送出問題" }).click();
  await questionRequest;
  try {
    await expect(next).toBeDisabled();
    expect(await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!).documentId, selectionKey))
      .toBe("00000000-0000-0000-0000-000000000089");
  } finally { releaseQuestion(); }
  await expect(next).toBeEnabled();
  await page.getByRole("button", { name: "刪除文件" }).click();
  await deleteRequest;
  try { await expect(next).toBeDisabled(); }
  finally { releaseDelete(); }
  await expect(next).toHaveCount(0);
});

test("READY next-document action waits for version upload and candidate resolution", async ({ page }) => {
  await seedUploadSelection(page);
  const documentId = "00000000-0000-0000-0000-000000000089";
  const newVersionId = "00000000-0000-0000-0000-000000000095";
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => {
    const candidate = route.request().url().includes(newVersionId);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: documentId,
      document_version_id: candidate ? newVersionId : "00000000-0000-0000-0000-000000000090",
      version_number: candidate ? 2 : 1, title: "含失敗候選版本的文件",
      status: candidate ? "FAILED" : "READY", is_active: !candidate,
      created_at: "2030-01-02T03:04:05Z", active_from: candidate ? null : "2030-01-02T03:04:05Z",
      failure_category: candidate ? "NORMALIZER" : null,
      message: candidate ? "新版無法處理" : "Ready",
    }) });
  });
  let releaseUpload!: () => void;
  const uploadGate = new Promise<void>(resolve => { releaseUpload = resolve; });
  let uploadStarted!: () => void;
  const uploadRequest = new Promise<void>(resolve => { uploadStarted = resolve; });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/uploads", async route => {
    uploadStarted();
    await uploadGate;
    return route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify({
      document_id: documentId, document_version_id: newVersionId,
      uploaded_file_id: "00000000-0000-0000-0000-000000000096",
      original_filename: "new-version.pdf", mime_type: "application/pdf",
      size_bytes: 4, sha256: "b".repeat(64), status: "PROCESSING",
    }) });
  });
  await openKnowledgeWorkspace(page);
  const next = page.getByRole("button", { name: "上傳下一份文件", exact: true });
  await expect(next).toBeEnabled();
  await page.getByLabel("新版文件").setInputFiles({ name: "new-version.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
  await page.getByRole("button", { name: "上傳新版本" }).click();
  await uploadRequest;
  try { await expect(next).toBeDisabled(); }
  finally { releaseUpload(); }
  await expect(page.getByText("FAILED", { exact: true })).toBeVisible();
  await expect(next).toHaveCount(0);
  await page.getByRole("button", { name: "保留 Active 並重試" }).click();
  await expect(next).toBeEnabled();
  expect((await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), selectionKey)).documentId).toBe(documentId);
});

test("pending delete prevents READY next-document reset", async ({ page }) => {
  await seedUploadSelection(page);
  await seedDeletePending(page);
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090",
      version_number: 1, title: "待刪除文件", status: "READY", is_active: true,
      created_at: "2030-01-02T03:04:05Z", active_from: "2030-01-02T03:04:05Z",
      failure_category: null, message: "Ready",
    }),
  }));
  await openKnowledgeWorkspace(page);
  await expect(page.getByText("待確認刪除", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "上傳下一份文件", exact: true })).toHaveCount(0);
  expect((await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), selectionKey)).documentId)
    .toBe("00000000-0000-0000-0000-000000000089");
  expect(await page.evaluate(key => sessionStorage.getItem(key), deletePendingKey)).not.toBeNull();
});

test("delete exact challenge enters normal SSO and persists IDs only", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  const issuer = "http://localhost:8081/realms/aibox";
  await page.route(`${issuer}/.well-known/openid-configuration`, route => route.fulfill({
    status: 200, contentType: "application/json", headers: { "Access-Control-Allow-Origin": "*" },
    body: JSON.stringify({ issuer, authorization_endpoint: `${issuer}/protocol/openid-connect/auth`,
      token_endpoint: `${issuer}/protocol/openid-connect/token`, userinfo_endpoint: `${issuer}/protocol/openid-connect/userinfo`,
      jwks_uri: `${issuer}/protocol/openid-connect/certs` }),
  }));
  await page.route(`${issuer}/protocol/openid-connect/auth?*`, route => route.fulfill({
    status: 200, contentType: "text/html", body: "<h1>Isolated SSO boundary</h1>" }));
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", route => route.fulfill({
    status: 201, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090",
      uploaded_file_id: "00000000-0000-0000-0000-000000000091",
      original_filename: "private-title.pdf", mime_type: "application/pdf", size_bytes: 4,
      sha256: "a".repeat(64), status: "PROCESSING" }),
  }));
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", route => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000089",
      document_version_id: "00000000-0000-0000-0000-000000000090", version_number: 1,
      title: "private-title", status: "READY", is_active: true, created_at: "2030-01-02T03:04:05Z",
      active_from: "2030-01-02T03:04:05Z", failure_category: null, message: "Ready" }),
  }));
  let deletes = 0;
  await page.route("**/api/v1/knowledge-bases/*/documents/*", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes += 1;
    expect(route.request().headers()["x-aibox-reauth-intent"]).toBeUndefined();
    return route.fulfill({ status: 403, contentType: "application/json",
      headers: { "X-AIBox-Reauth-Intent": deleteIntent },
      body: JSON.stringify({ detail: { code: "document_cleanup_reauth_required", message: "請重新登入" } }) });
  });
  await openKnowledgeWorkspace(page);
  await page.getByLabel("上傳文件").setInputFiles({ name: "private-title.pdf", mimeType: "application/pdf", buffer: Buffer.from("data") });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByRole("button", { name: /刪除文件/u })).toBeEnabled();
  await page.getByRole("button", { name: /刪除文件/u }).click();
  await expect(page).toHaveURL(/protocol\/openid-connect\/auth\?/u);
  expect(new URL(page.url()).searchParams.get("prompt")).toBe("login");
  expect(deletes).toBe(1);
  // Isolated return, not real IdP acceptance; pending survives and nothing auto deletes.
  await openKnowledgeWorkspace(page);
  await expect(page.getByText("待確認刪除", { exact: true })).toBeVisible();
  const pending = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), deletePendingKey);
  expect(Object.keys(pending).sort()).toEqual(["documentId", "identityScope", "intent", "knowledgeBaseId", "operation"]);
  expect(JSON.stringify(pending)).not.toContain("private-title");
  expect(deletes).toBe(1);
});
async function seedDeletePending(page: Page, scope?: string) {
  await seedAuthenticatedTenant(page);
  await page.addInitScript(({ key, intent, identityScope }) => {
    if (localStorage.getItem("__deleteSeeded")) return;
    sessionStorage.setItem(key, JSON.stringify({ operation: "manual-upload-delete", identityScope,
      knowledgeBaseId: "00000000-0000-0000-0000-000000000010",
      documentId: "00000000-0000-0000-0000-000000000089", intent }));
    localStorage.setItem("__deleteSeeded", "1");
  }, { key: deletePendingKey, intent: deleteIntent,
    identityScope: scope ?? "00000000-0000-0000-0000-000000000004:00000000-0000-0000-0000-000000000001:00000000-0000-0000-0000-000000000005" });
}

test("delete reauthentication return never auto deletes and requires explicit confirmation", async ({ page }) => {
  await seedDeletePending(page);
  let deletes = 0;
  await page.route("**/api/v1/knowledge-bases/*/documents/*", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deletes += 1;
    expect(route.request().headers()["x-aibox-reauth-intent"]).toBe(deleteIntent);
    expect(route.request().headers().authorization).toBe("Bearer demo-access-token");
    expect(route.request().postData()).toBeNull();
    return route.fulfill({ status: 202, contentType: "application/json",
      body: JSON.stringify({ document_id: "00000000-0000-0000-0000-000000000089", status: "DELETING" }) });
  });
  await openKnowledgeWorkspace(page);
  await expect(page.getByText("待確認刪除", { exact: true })).toBeVisible();
  expect(deletes).toBe(0);
  await page.getByRole("button", { name: "確認刪除", exact: true }).click();
  await expect(page.getByText("刪除已受理。", { exact: true })).toBeVisible();
  expect(deletes).toBe(1);
  expect(await page.evaluate(key => sessionStorage.getItem(key), deletePendingKey)).toBeNull();
});

for (const action of ["cancel", "scope", "logout"] as const) {
  test(`delete pending cleared on ${action} without DELETE`, async ({ page }) => {
    await seedDeletePending(page, action === "scope" ? "other:user:membership" : undefined);
    let deletes = 0;
    await page.route("**/api/v1/knowledge-bases/*/documents/*", route => {
      if (route.request().method() === "DELETE") deletes += 1;
      return route.fulfill({ status: 404, body: "{}" });
    });
    await openKnowledgeWorkspace(page);
    if (action === "cancel") await page.getByRole("button", { name: "取消刪除", exact: true }).click();
    if (action === "logout") await page.getByRole("button", { name: "登出本機 Session" }).click();
    await expect.poll(() => page.evaluate(key => sessionStorage.getItem(key), deletePendingKey)).toBeNull();
    expect(deletes).toBe(0);
  });
}

test("delete cannot cancel a confirmation already submitted", async ({ page }) => {
  await seedDeletePending(page);
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let started!: () => void;
  const requestStarted = new Promise<void>(resolve => { started = resolve; });
  await page.route("**/api/v1/knowledge-bases/*/documents/*", async route => {
    started();
    await gate;
    await route.fulfill({ status: 202, contentType: "application/json",
      body: JSON.stringify({ document_id: "00000000-0000-0000-0000-000000000089", status: "DELETING" }) });
  });
  await openKnowledgeWorkspace(page);
  await page.getByRole("button", { name: "確認刪除", exact: true }).click();
  await requestStarted;
  try {
    await expect(page.getByRole("button", { name: "取消刪除", exact: true })).toBeDisabled();
  } finally { release(); }
  await expect(page.getByText("刪除已受理。", { exact: true })).toBeVisible();
  expect(await page.evaluate(key => sessionStorage.getItem(key), deletePendingKey)).toBeNull();
});

test("delete delayed challenge after real oidc-client renewal cannot replace pending", async ({ page }) => {
  await seedDeletePending(page);
  const issuer = "http://localhost:8081/realms/aibox";
  await page.addInitScript(({ issuer }) => {
    const key = `oidc.user:${issuer}:ai-box-web`;
    const user = JSON.parse(sessionStorage.getItem(key)!);
    user.refresh_token = "synthetic-delete-refresh";
    user.expires_at = Math.floor(Date.now() / 1000) + 63;
    sessionStorage.setItem(key, JSON.stringify(user));
  }, { issuer });
  let releaseRefresh!: () => void;
  const refreshGate = new Promise<void>(resolve => { releaseRefresh = resolve; });
  await page.route(`${issuer}/.well-known/openid-configuration`, route => route.fulfill({
    status: 200, contentType: "application/json", headers: { "Access-Control-Allow-Origin": "*" },
    body: JSON.stringify({ issuer, authorization_endpoint: `${issuer}/protocol/openid-connect/auth`,
      token_endpoint: `${issuer}/protocol/openid-connect/token`, userinfo_endpoint: `${issuer}/protocol/openid-connect/userinfo`,
      jwks_uri: `${issuer}/protocol/openid-connect/certs` }),
  }));
  await page.route(`${issuer}/protocol/openid-connect/token`, async route => {
    expect(new URLSearchParams(route.request().postData()!).get("grant_type")).toBe("refresh_token");
    await refreshGate;
    await route.fulfill({ status: 200, contentType: "application/json",
      headers: { "Access-Control-Allow-Origin": "*" }, body: JSON.stringify({
        access_token: "renewed-delete-token", refresh_token: "synthetic-next-refresh",
        expires_in: 300, token_type: "Bearer", scope: "openid profile email" }) });
  });
  await page.route(`${issuer}/protocol/openid-connect/userinfo`, route => route.fulfill({
    status: route.request().method() === "OPTIONS" ? 204 : 200,
    contentType: "application/json", headers: { "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Headers": "Authorization", "Access-Control-Allow-Methods": "GET" },
    body: route.request().method() === "OPTIONS" ? "" : JSON.stringify({ sub: "demo-user", preferred_username: "demo-user" }),
  }));
  let newBearerSeen = false;
  await page.route("**/api/v1/knowledge-bases/current", route => {
    newBearerSeen ||= route.request().headers().authorization === "Bearer renewed-delete-token";
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      knowledge_base_id: "00000000-0000-0000-0000-000000000010", name: "Enterprise Knowledge", status: "ACTIVE" }) });
  });
  let releaseDelete!: () => void;
  const deleteGate = new Promise<void>(resolve => { releaseDelete = resolve; });
  let started!: () => void;
  const requestStarted = new Promise<void>(resolve => { started = resolve; });
  let deletes = 0;
  await page.route("**/api/v1/knowledge-bases/*/documents/*", async route => {
    deletes += 1;
    started();
    await deleteGate;
    await route.fulfill({ status: 403, contentType: "application/json",
      headers: { "X-AIBox-Reauth-Intent": "00000000-0000-4000-8000-000000000099" },
      body: JSON.stringify({ detail: { code: "document_cleanup_reauth_required", message: "old challenge" } }) });
  });
  await openKnowledgeWorkspace(page);
  await page.getByRole("button", { name: "確認刪除", exact: true }).click();
  await requestStarted;
  releaseRefresh();
  try {
    await expect.poll(() => newBearerSeen, { timeout: 10000 }).toBe(true);
    await expect(page.getByRole("button", { name: "取消刪除", exact: true })).toBeDisabled();
    await expect(page.getByRole("button", { name: /確認刪除/u })).toBeDisabled();
    expect(deletes).toBe(1);
  }
  finally { releaseDelete(); }
  await page.evaluate(() => new Promise<void>(resolve => setTimeout(resolve, 100)));
  await expect(page).toHaveURL(/\/$/u);
  expect(deletes).toBe(1);
  const pending = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), deletePendingKey);
  expect(pending.intent).toBe(deleteIntent);
  await expect(page.getByText("待確認刪除", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "取消刪除", exact: true })).toBeEnabled();
});

test("citation display groups repeated locations without dropping distinct versions", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  const citations = [2, 3, 3, 3, 2, 2, 3, 2].map((slide, index) => ({
    citation_id: `citation-${index}`,
    ordinal: index + 1,
    document_id: "document-one",
    document_version_id: "version-one",
    source_id: null,
    locator: { kind: "pptx", slide },
    display_snapshot: { document_title: "設備導入", document_version_number: 1 },
    source_snapshot: { source_type: "MANUAL_UPLOAD" },
  }));
  citations.push({ ...citations[0], citation_id: "other-version", ordinal: 9,
    document_version_id: "version-two",
    display_snapshot: { document_title: "設備導入", document_version_number: 2 } });
  const answer = { message_id: "answer", ordinal: 2, role: "ASSISTANT",
    content: "請提供設備序號。[E1] 安裝資料見 [E5]，另一版本見 [E9]。", answer_status: "ANSWERED", citations,
    trace_id: "trace", created_at: "2030-01-02T03:04:06Z" };
  await page.route("**/api/v1/chat/query", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ ...answer, conversation_id: "conversation" }),
  }));
  await page.route("**/api/v1/conversations/*/messages?**", route => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ conversation_id: "conversation", messages: [answer], next_cursor: null }),
  }));
  await openKnowledgeWorkspace(page);
  await page.getByPlaceholder("針對已授權文件提問").fill("要準備什麼？");
  await page.getByRole("button", { name: "送出問題" }).click();
  const citationTags = page.locator(".manual-upload-citations .ant-tag");
  await expect.soft(citationTags).toHaveCount(3);
  // Grouping presentation must retain every original evidence ordinal, not
  // silently keep only the first citation at a shared document location.
  await expect(citationTags).toHaveText([
    /\[E1\].*\[E5\].*\[E6\].*\[E8\].*設備導入.*文件版本 1.*2/,
    /\[E2\].*\[E3\].*\[E4\].*\[E7\].*設備導入.*文件版本 1.*3/,
    /\[E9\].*設備導入.*文件版本 2.*2/,
  ]);
});

async function openKnowledgeWorkspace(page: Page) {
  await page.goto("/");
  if (publicDemoMode) {
    await page.getByRole("menuitem", { name: "知識庫" }).click();
    await expect.poll(() => new URL(page.url()).pathname).toBe("/");
  }
}

async function seedAuthenticatedTenant(page: Page) {
  await page.addInitScript(() => {
    window.sessionStorage.setItem(
      "oidc.user:http://localhost:8081/realms/aibox:ai-box-web",
      JSON.stringify({
        access_token: "demo-access-token",
        token_type: "Bearer",
        scope: "openid profile email",
        profile: {
          iss: "http://localhost:8081/realms/aibox",
          aud: "ai-box-web",
          sub: "demo-user",
          preferred_username: "demo-user",
        },
        expires_at: 4_102_444_800,
      }),
    );
  });
  await page.route("**/api/v1/health", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ status: "HEALTHY", checks: { database: true } }),
  }));
  await page.route("**/api/v1/runtime/health", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ status: "HEALTHY", checks: { dify: true } }),
  }));
  await page.route("**/api/v1/version", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      app_name: "AI Box Gateway",
      version: "0.1.0",
      environment: "test",
      deployment_mode: "CUSTOMER_OWNED_CLOUD_PRIVATE",
    }),
  }));
  await page.route("**/api/v1/me", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      user_id: "00000000-0000-0000-0000-000000000004",
      display_name: "Demo User",
      tenant_id: "00000000-0000-0000-0000-000000000001",
      membership_id: "00000000-0000-0000-0000-000000000005",
      membership_status: "ACTIVE",
      department_id: null,
      roles: ["KNOWLEDGE_READER"],
      identity_provider: "KEYCLOAK",
      authentication_assurance: "STANDARD",
    }),
  }));
  await page.route("**/api/v1/tenant", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      tenant_id: "00000000-0000-0000-0000-000000000001",
      name: "Demo Enterprise",
      status: "ACTIVE",
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/current", (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      knowledge_base_id: "00000000-0000-0000-0000-000000000010",
      name: "Enterprise Knowledge",
      status: "ACTIVE",
    }),
  }));
}


test("manual upload demo reaches READY, renders persisted citations, versions, and removes data", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  let versionNumber = 1;
  let deleted = false;
  let uploadRequests = 0;
  let queryRequests = 0;
  let conversationMessages = [
    {
      message_id: "00000000-0000-0000-0000-000000000031",
      ordinal: 1,
      role: "USER",
      content: "請問休假規則？",
      answer_status: null,
      trace_id: "trace-user",
      created_at: "2030-01-02T03:04:05Z",
      citations: [],
    },
    {
      message_id: "00000000-0000-0000-0000-000000000032",
      ordinal: 2,
      role: "ASSISTANT",
      content: "每年有十天特休。",
      answer_status: "ANSWERED",
      trace_id: "trace-answer",
      created_at: "2030-01-02T03:04:06Z",
      citations: [{
        citation_id: "00000000-0000-0000-0000-000000000033",
        ordinal: 1,
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        source_id: null,
        locator: { kind: "pdf", page: 3 },
        display_snapshot: { document_title: "員工手冊", document_version_number: 1 },
        source_snapshot: { source_type: "MANUAL_UPLOAD" },
      }, {
        citation_id: "00000000-0000-0000-0000-000000000034",
        ordinal: 2,
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        source_id: null,
        locator: { kind: "pptx", slide: 4 },
        display_snapshot: { document_title: "教育簡報", document_version_number: 1 },
        source_snapshot: { source_type: "MANUAL_UPLOAD" },
      }, {
        citation_id: "00000000-0000-0000-0000-000000000035",
        ordinal: 3,
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        source_id: null,
        locator: {
          kind: "xlsx",
          sheet: "營運",
          row_start: 2,
          row_end: 5,
          column_start: 1,
          column_end: 3,
        },
        display_snapshot: { document_title: "統計表", document_version_number: 1 },
        source_snapshot: { source_type: "MANUAL_UPLOAD" },
      }, {
        citation_id: "00000000-0000-0000-0000-000000000036",
        ordinal: 4,
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000021",
        source_id: null,
        locator: {
          kind: "docx",
          heading_path: ["規範", "休假"],
          block_start: 1,
          block_end: 2,
        },
        display_snapshot: { document_title: "公司規範", document_version_number: 1 },
        source_snapshot: { source_type: "MANUAL_UPLOAD" },
      }],
    },
  ];

  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", async (route) => {
    uploadRequests += 1;
    expect(route.request().headers()["authorization"]).toBe("Bearer demo-access-token");
    const isSecondDocument = uploadRequests === 2;
    await route.fulfill({
      status: 201,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: isSecondDocument
          ? "00000000-0000-0000-0000-000000000050"
          : "00000000-0000-0000-0000-000000000020",
        document_version_id: isSecondDocument
          ? "00000000-0000-0000-0000-000000000051"
          : "00000000-0000-0000-0000-000000000021",
        uploaded_file_id: isSecondDocument
          ? "00000000-0000-0000-0000-000000000052"
          : "00000000-0000-0000-0000-000000000022",
        original_filename: isSecondDocument ? "policy.docx" : "handbook.pdf",
        mime_type: isSecondDocument
          ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
          : "application/pdf",
        size_bytes: 12,
        sha256: (isSecondDocument ? "c" : "a").repeat(64),
        status: "PROCESSING",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/uploads", async (route) => {
    versionNumber = 2;
    await route.fulfill({
      status: 201,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: "00000000-0000-0000-0000-000000000020",
        document_version_id: "00000000-0000-0000-0000-000000000023",
        uploaded_file_id: "00000000-0000-0000-0000-000000000024",
        original_filename: "handbook-v2.pdf",
        mime_type: "application/pdf",
        size_bytes: 14,
        sha256: "b".repeat(64),
        status: "PROCESSING",
      }),
    });
  });
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    if (deleted) {
      const isDeletedDocument = route.request().url().includes("00000000-0000-0000-0000-000000000020");
      if (isDeletedDocument) {
        await route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
        return;
      }
    }
    const isSecondDocument = route.request().url().includes("00000000-0000-0000-0000-000000000050");
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: isSecondDocument
          ? "00000000-0000-0000-0000-000000000050"
          : "00000000-0000-0000-0000-000000000020",
        document_version_id: isSecondDocument
          ? "00000000-0000-0000-0000-000000000051"
          : versionNumber === 1
          ? "00000000-0000-0000-0000-000000000021"
          : "00000000-0000-0000-0000-000000000023",
        version_number: isSecondDocument ? 1 : versionNumber,
        title: isSecondDocument ? "第二份政策" : "員工手冊",
        status: "READY",
        is_active: true,
        created_at: "2030-01-02T03:04:05Z",
        active_from: "2030-01-02T03:04:06Z",
        failure_category: null,
        message: "Ready",
      }),
    });
  });
  await page.route("**/api/v1/chat/query", async (route) => {
    queryRequests += 1;
    const request = route.request().postDataJSON() as Record<string, string>;
    if (queryRequests === 2) {
      expect(request.conversation_id).toBe("00000000-0000-0000-0000-000000000030");
      conversationMessages = [...conversationMessages, {
        message_id: "00000000-0000-0000-0000-000000000037",
        ordinal: 3,
        role: "USER",
        content: "新版增加了什麼？",
        answer_status: null,
        trace_id: "trace-v2-user",
        created_at: "2030-01-02T03:05:05Z",
        citations: [],
      }, {
        message_id: "00000000-0000-0000-0000-000000000038",
        ordinal: 4,
        role: "ASSISTANT",
        content: "新版增加遠端工作規則。",
        answer_status: "ANSWERED",
        trace_id: "trace-v2-answer",
        created_at: "2030-01-02T03:05:06Z",
        citations: [{
          citation_id: "00000000-0000-0000-0000-000000000039",
          ordinal: 1,
          document_id: "00000000-0000-0000-0000-000000000020",
          document_version_id: "00000000-0000-0000-0000-000000000023",
          source_id: null,
          locator: { kind: "pdf", page: 5 },
          display_snapshot: { document_title: "員工手冊", document_version_number: 2 },
          source_snapshot: { source_type: "MANUAL_UPLOAD" },
        }],
      }];
    }
    if (queryRequests === 3) {
      expect(request.conversation_id).toBe("00000000-0000-0000-0000-000000000030");
      conversationMessages = [...conversationMessages, {
        message_id: "00000000-0000-0000-0000-000000000040",
        ordinal: 5,
        role: "USER",
        content: "已刪除文件的規則？",
        answer_status: null,
        trace_id: "trace-deleted-user",
        created_at: "2030-01-02T03:06:05Z",
        citations: [],
      }, {
        message_id: "00000000-0000-0000-0000-000000000041",
        ordinal: 6,
        role: "ASSISTANT",
        content: "目前沒有可用來源。",
        answer_status: "NO_SOURCE",
        trace_id: "trace-deleted-answer",
        created_at: "2030-01-02T03:06:06Z",
        citations: [],
      }];
    }
    if (queryRequests === 4) {
      expect(request.conversation_id).toBeUndefined();
      conversationMessages = [{
        message_id: "00000000-0000-0000-0000-000000000060",
        ordinal: 1,
        role: "USER",
        content: "第二份政策內容？",
        answer_status: null,
        trace_id: "trace-second-user",
        created_at: "2030-01-02T03:07:05Z",
        citations: [],
      }, {
        message_id: "00000000-0000-0000-0000-000000000061",
        ordinal: 2,
        role: "ASSISTANT",
        content: "第二份文件已可查詢。",
        answer_status: "ANSWERED",
        trace_id: "trace-second-answer",
        created_at: "2030-01-02T03:07:06Z",
        citations: [{
          citation_id: "00000000-0000-0000-0000-000000000062",
          ordinal: 1,
          document_id: "00000000-0000-0000-0000-000000000050",
          document_version_id: "00000000-0000-0000-0000-000000000051",
          source_id: null,
          locator: {
            kind: "docx",
            heading_path: ["第二份政策"],
            block_start: 1,
            block_end: 1,
          },
          display_snapshot: { document_title: "第二份政策", document_version_number: 1 },
          source_snapshot: { source_type: "MANUAL_UPLOAD" },
        }],
      }];
    }
    const responseConversationId = queryRequests === 4
      ? "00000000-0000-0000-0000-000000000059"
      : "00000000-0000-0000-0000-000000000030";
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        conversation_id: responseConversationId,
        message_id: queryRequests === 1
          ? "00000000-0000-0000-0000-000000000032"
          : queryRequests === 2
            ? "00000000-0000-0000-0000-000000000038"
            : queryRequests === 3
              ? "00000000-0000-0000-0000-000000000041"
              : "00000000-0000-0000-0000-000000000061",
        answer_status: queryRequests === 3 ? "NO_SOURCE" : "ANSWERED",
        content: queryRequests === 1
          ? "每年有十天特休。"
          : queryRequests === 2
            ? "新版增加遠端工作規則。"
            : queryRequests === 3
              ? "目前沒有可用來源。"
              : "第二份文件已可查詢。",
        citations: [],
        trace_id: `trace-query-${queryRequests}`,
      }),
    });
  });
  await page.route("**/api/v1/conversations/*/messages?**", async (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      conversation_id: route.request().url().includes("00000000-0000-0000-0000-000000000059")
        ? "00000000-0000-0000-0000-000000000059"
        : "00000000-0000-0000-0000-000000000030",
      messages: conversationMessages,
      has_more: false,
      next_after_ordinal: null,
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/*/documents/*", async (route) => {
    if (route.request().method() !== "DELETE") {
      await route.fallback();
      return;
    }
    const completed = deleted;
    deleted = true;
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: "00000000-0000-0000-0000-000000000020",
        status: completed ? "DELETED" : "DELETING",
      }),
    });
  });

  await openKnowledgeWorkspace(page);
  await expect(page.getByText("Manual Upload Hero Demo", { exact: true })).toBeVisible();
  await page.getByLabel("文件標題").fill("員工手冊");
  await page.getByLabel("上傳文件").setInputFiles({
    name: "handbook.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("demo-pdf"),
  });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByText("READY", { exact: true }).last()).toBeVisible();
  expect(uploadRequests).toBe(1);

  await page.getByLabel("問題").fill("請問休假規則？");
  await page.getByLabel("問題").press("Enter");
  await expect.poll(() => queryRequests).toBe(1);
  await expect(page.getByText("每年有十天特休。", { exact: true })).toBeVisible();
  await expect(page.getByText("[E1] · 員工手冊 · 文件版本 1 · 第 3 頁", { exact: true })).toBeVisible();
  await expect(page.getByText("[E2] · 教育簡報 · 文件版本 1 · 第 4 張投影片", { exact: true })).toBeVisible();
  await expect(page.getByText("[E3] · 統計表 · 文件版本 1 · 營運，列 2-5，欄 1-3", { exact: true })).toBeVisible();
  await expect(page.getByText("[E4] · 公司規範 · 文件版本 1 · 規範 > 休假，區塊 1-2", { exact: true })).toBeVisible();

  await page.getByLabel("新版文件").setInputFiles({
    name: "handbook-v2.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("demo-pdf-v2"),
  });
  await page.getByRole("button", { name: "上傳新版本" }).click();
  await expect.poll(() => versionNumber).toBe(2);
  await expect(page.getByText("Version 2", { exact: true })).toBeVisible();

  await page.getByLabel("問題").fill("新版增加了什麼？");
  await page.getByRole("button", { name: "送出問題" }).click();
  await expect(page.getByText("新版增加遠端工作規則。", { exact: true })).toBeVisible();
  await expect(page.getByText("[E1] · 員工手冊 · 文件版本 2 · 第 5 頁", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "刪除文件" }).click();
  await expect(page.getByText("REMOVED", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "繼續檢查刪除狀態" }).click();
  await expect(page.getByText("REMOVED", { exact: true })).toBeVisible();
  await expect(page.locator(".manual-upload-document")).toContainText("文件已移除，不再用於新問答。");
  await expect(page.getByText("[E1] · 員工手冊 · 文件版本 1 · 第 3 頁", { exact: true })).toBeVisible();
  await expect(page.getByText("[E1] · 員工手冊 · 文件版本 2 · 第 5 頁", { exact: true })).toBeVisible();

  await page.getByLabel("問題").fill("已刪除文件的規則？");
  await page.getByRole("button", { name: "送出問題" }).click();
  const postDeleteAnswer = page.locator("article.manual-upload-message.assistant").filter({
    hasText: "目前沒有可用來源。",
  });
  await expect(postDeleteAnswer).toBeVisible();
  await expect(postDeleteAnswer.locator(".manual-upload-citations")).toHaveCount(0);

  await page.getByRole("button", { name: "開始另一份文件" }).click();
  await expect(page.getByRole("button", { name: "上傳並建立索引" })).toBeVisible();
  await expect(page.getByText("每年有十天特休。", { exact: true })).toHaveCount(0);
  await expect(page.getByText("[E1] · 員工手冊 · 文件版本 1 · 第 3 頁", { exact: true })).toHaveCount(0);

  await page.getByLabel("文件標題").fill("第二份政策");
  await page.getByLabel("上傳文件").setInputFiles({
    name: "policy.docx",
    mimeType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    buffer: Buffer.from("demo-docx"),
  });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByText("第二份政策", { exact: true }).first()).toBeVisible();
  await page.getByLabel("問題").fill("第二份政策內容？");
  await page.getByRole("button", { name: "送出問題" }).click();
  await expect(page.getByText("第二份文件已可查詢。", { exact: true })).toBeVisible();
  await expect(page.getByText("[E1] · 第二份政策 · 文件版本 1 · 第二份政策，區塊 1-1", { exact: true })).toBeVisible();
  expect(uploadRequests).toBe(2);
});


test("manual upload query uses Enter, preserves Shift+Enter, and suppresses duplicate pending submits", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  let queryRequests = 0;
  let releaseQuery!: () => void;
  const queryGate = new Promise<void>((resolve) => {
    releaseQuery = resolve;
  });

  await page.route("**/api/v1/chat/query", async (route) => {
    queryRequests += 1;
    await queryGate;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        conversation_id: "00000000-0000-0000-0000-000000000080",
        message_id: "00000000-0000-0000-0000-000000000081",
        answer_status: "ANSWERED",
        content: "鍵盤測試完成。",
        citations: [],
        trace_id: "trace-keyboard-submit",
      }),
    });
  });
  await page.route("**/api/v1/conversations/*/messages?**", async (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      conversation_id: "00000000-0000-0000-0000-000000000080",
      messages: [{
        message_id: "00000000-0000-0000-0000-000000000081",
        ordinal: 1,
        role: "ASSISTANT",
        content: "鍵盤測試完成。",
        answer_status: "ANSWERED",
        trace_id: "trace-keyboard-submit",
        created_at: "2030-01-02T03:04:05Z",
        citations: [],
      }],
      has_more: false,
      next_after_ordinal: null,
    }),
  }));

  await openKnowledgeWorkspace(page);
  const input = page.getByLabel("問題");
  await expect(input).toBeVisible();

  await input.fill("   ");
  await input.press("Enter");
  await expect.poll(() => queryRequests).toBe(0);

  await input.fill("第一行");
  await input.press("Shift+Enter");
  await input.pressSequentially("第二行");
  await expect(input).toHaveValue("第一行\n第二行");

  await input.press("Enter");
  await expect.poll(() => queryRequests).toBe(1);
  await input.press("Enter");
  await expect.poll(() => queryRequests).toBe(1);
  await expect(input).toHaveValue("第一行\n第二行");

  releaseQuery();
  await expect(page.getByText("鍵盤測試完成。", { exact: true })).toBeVisible();
});


test("a processing timeout can continue polling without becoming FAILED", async ({ page }) => {
  await page.clock.install({ time: new Date("2030-01-02T03:04:05Z") });
  await seedAuthenticatedTenant(page);
  let ready = false;
  let statusRequests = 0;

  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", async (route) => route.fulfill({
    status: 201,
    contentType: "application/json",
    body: JSON.stringify({
      document_id: "00000000-0000-0000-0000-000000000070",
      document_version_id: "00000000-0000-0000-0000-000000000071",
      uploaded_file_id: "00000000-0000-0000-0000-000000000072",
      original_filename: "slow.pdf",
      mime_type: "application/pdf",
      size_bytes: 12,
      sha256: "d".repeat(64),
      status: "PROCESSING",
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", async (route) => {
    statusRequests += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        document_id: "00000000-0000-0000-0000-000000000070",
        document_version_id: "00000000-0000-0000-0000-000000000071",
        version_number: 1,
        title: "慢速文件",
        status: ready ? "READY" : "PROCESSING",
        is_active: ready,
        created_at: "2030-01-02T03:04:05Z",
        active_from: ready ? "2030-01-02T03:06:05Z" : null,
        failure_category: null,
        message: ready ? "Ready" : "仍在處理",
      }),
    });
  });

  await openKnowledgeWorkspace(page);
  await page.getByLabel("上傳文件").setInputFiles({
    name: "slow.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("slow-demo-pdf"),
  });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect.poll(() => statusRequests).toBeGreaterThan(0);
  await page.clock.runFor(91_000);

  await expect(page.getByText("PROCESSING", { exact: true }).last()).toBeVisible();
  await expect(page.getByText("FAILED", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "繼續檢查" })).toBeVisible();

  ready = true;
  await page.getByRole("button", { name: "繼續檢查" }).click();
  await expect(page.getByText("READY", { exact: true }).last()).toBeVisible();
});


test("initial FAILED upload can be removed without an active version", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  let deletes = 0;
  const documentId = "00000000-0000-0000-0000-000000000080";
  const versionId = "00000000-0000-0000-0000-000000000081";
  await page.route("**/api/v1/knowledge-bases/*/documents/uploads", (route) => route.fulfill({
    status: 201, contentType: "application/json",
    body: JSON.stringify({ document_id: documentId, document_version_id: versionId,
      uploaded_file_id: "00000000-0000-0000-0000-000000000082",
      original_filename: "corrupt.pdf", mime_type: "application/pdf",
      size_bytes: 12, sha256: "e".repeat(64), status: "PROCESSING" }),
  }));
  await page.route("**/api/v1/knowledge-bases/*/documents/*/versions/*", (route) => route.fulfill({
    status: deletes ? 404 : 200, contentType: "application/json",
    body: JSON.stringify(deletes ? { detail: "Not found" } : {
      document_id: documentId, document_version_id: versionId, version_number: 1,
      title: "損壞文件", status: "FAILED", is_active: false,
      created_at: "2030-01-02T03:04:05Z", active_from: null,
      failure_category: "NORMALIZER", message: "文件無法讀取。",
    }),
  }));
  await page.route("**/api/v1/knowledge-bases/*/documents/*", async (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    expect(route.request().url()).toContain(documentId);
    deletes += 1;
    await route.fulfill({ status: 202, contentType: "application/json",
      body: JSON.stringify({ document_id: documentId, status: deletes > 1 ? "DELETED" : "DELETING" }) });
  });
  await openKnowledgeWorkspace(page);
  await page.getByLabel("上傳文件").setInputFiles({ name: "corrupt.pdf",
    mimeType: "application/pdf", buffer: Buffer.from("%PDF-broken") });
  await page.getByRole("button", { name: "上傳並建立索引" }).click();
  await expect(page.getByText("FAILED", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "刪除文件" }).click({ timeout: 3000 });
  await expect.poll(() => deletes).toBe(1);
  await expect(page.getByRole("button", { name: "開始另一份文件" })).toHaveCount(0);
  await expect(page.getByText("REMOVED", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "繼續檢查刪除狀態" })).toBeEnabled();
  await page.getByRole("button", { name: "繼續檢查刪除狀態" }).click();
  await expect(page.getByText("REMOVED", { exact: true })).toBeVisible();
  expect(deletes).toBe(2);
  await expect(page.getByRole("button", { name: "刪除文件" })).toHaveCount(0);
});

test("DENIED remains distinct and never renders citations", async ({ page }) => {
  await seedAuthenticatedTenant(page);
  await page.route("**/api/v1/chat/query", async (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      conversation_id: "00000000-0000-0000-0000-000000000040",
      message_id: "00000000-0000-0000-0000-000000000041",
      answer_status: "DENIED",
      content: "你沒有權限存取此知識庫內容。",
      citations: [],
      trace_id: "trace-denied",
    }),
  }));
  await page.route("**/api/v1/conversations/*/messages?**", async (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      conversation_id: "00000000-0000-0000-0000-000000000040",
      messages: [{
        message_id: "00000000-0000-0000-0000-000000000041",
        ordinal: 1,
        role: "ASSISTANT",
        content: "你沒有權限存取此知識庫內容。",
        answer_status: "DENIED",
        trace_id: "trace-denied",
        created_at: "2030-01-02T03:04:05Z",
        citations: [],
      }],
      has_more: false,
      next_after_ordinal: null,
    }),
  }));

  await openKnowledgeWorkspace(page);
  await page.getByLabel("問題").fill("請給我機密資料");
  await page.getByRole("button", { name: "送出問題" }).click();
  await expect(page.getByText("DENIED", { exact: true })).toBeVisible();
  await expect(page.getByText("你沒有權限存取此知識庫內容。", { exact: true })).toBeVisible();
  await expect(page.getByText(/第 \d+ 頁/)).toHaveCount(0);
});
