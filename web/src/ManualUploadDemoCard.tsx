import {
  DeleteOutlined,
  FileAddOutlined,
  SendOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Divider,
  Input,
  Space,
  Tag,
  Typography,
} from "antd";
import { useCallback, useEffect, useRef, useState } from "react";
import { citationVersionLabel, groupCitationsForDisplay } from "./citationDisplay";
import { beginLogin } from "./auth";
import { clearManualUploadSelection, readManualUploadSelection, saveManualUploadSelection } from "./manualUploadSelection";
import { clearPendingManualUploadDelete, readPendingManualUploadDelete, savePendingManualUploadDelete,
  type PendingManualUploadDelete } from "./manualUploadDeletePending";

import {
  APIError,
  deleteManualUploadDocument,
  getConversationMessages,
  getCurrentKnowledgeBase,
  getDocumentVersionStatus,
  queryKnowledgeBase,
  uploadDocument,
  uploadDocumentVersion,
  type ConversationCitationResponse,
  type ConversationMessageResponse,
  type CurrentKnowledgeBaseResponse,
  type DocumentVersionStatusResponse,
  type ManualUploadResponse,
} from "./api";

const { Paragraph, Text, Title } = Typography;
const ACCEPTED_EXTENSIONS = new Set(["pdf", "docx", "xlsx", "pptx"]);
const VERSION_POLL_INTERVAL_MS = 1_500;
const VERSION_POLL_TIMEOUT_MS = 90_000;

type VisibleVersion = {
  documentVersionId: string;
  filename: string | null;
  status: "PROCESSING" | "READY" | "FAILED";
  versionNumber: number | null;
  isActive: boolean;
  message: string;
};

type VisibleDocument = {
  documentId: string;
  title: string;
  activeVersion: VisibleVersion | null;
  candidateVersion: VisibleVersion | null;
  lifecycle: "ACTIVE" | "DELETING" | "REMOVED";
};

function sleep(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

function extensionOf(file: File): string {
  return file.name.split(".").pop()?.toLowerCase() ?? "";
}

function pendingVersion(upload: ManualUploadResponse): VisibleVersion {
  return {
    documentVersionId: upload.document_version_id,
    filename: upload.original_filename,
    status: "PROCESSING",
    versionNumber: null,
    isActive: false,
    message: "已接收文件，正在解析、索引及驗證引用。",
  };
}

function visibleVersion(
  result: DocumentVersionStatusResponse,
  filename: string | null,
): VisibleVersion {
  return {
    documentVersionId: result.document_version_id,
    filename,
    status: result.status,
    versionNumber: result.version_number,
    isActive: result.is_active,
    message: result.message,
  };
}

function snapshotTitle(citation: ConversationCitationResponse): string {
  for (const key of ["document_title", "title", "original_filename"]) {
    const value = citation.display_snapshot[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return `文件引用 ${citation.ordinal}`;
}

export function formatEvidenceLocator(locator: Record<string, unknown>): string {
  if (locator.kind === "pdf" && Number.isInteger(locator.page)) {
    return `第 ${String(locator.page)} 頁`;
  }
  if (locator.kind === "pptx" && Number.isInteger(locator.slide)) {
    return `第 ${String(locator.slide)} 張投影片`;
  }
  if (
    locator.kind === "xlsx"
    && typeof locator.sheet === "string"
    && Number.isInteger(locator.row_start)
    && Number.isInteger(locator.row_end)
    && Number.isInteger(locator.column_start)
    && Number.isInteger(locator.column_end)
  ) {
    return `${locator.sheet}，列 ${String(locator.row_start)}-${String(locator.row_end)}，欄 ${String(locator.column_start)}-${String(locator.column_end)}`;
  }
  if (
    locator.kind === "docx"
    && Array.isArray(locator.heading_path)
    && locator.heading_path.every((item) => typeof item === "string")
    && Number.isInteger(locator.block_start)
    && Number.isInteger(locator.block_end)
  ) {
    const heading = locator.heading_path.join(" > ") || "未命名段落";
    return `${heading}，區塊 ${String(locator.block_start)}-${String(locator.block_end)}`;
  }
  return "位置資訊無法顯示";
}

function statusColor(status: VisibleVersion["status"]): string {
  if (status === "READY") return "success";
  if (status === "FAILED") return "error";
  return "processing";
}

export default function ManualUploadDemoCard({ accessToken, identityScope }: { accessToken: string; identityScope: string }) {
  const mounted = useRef(true);
  const scopeRef = useRef(identityScope);
  scopeRef.current = identityScope;
  const deleteEpoch = useRef(0);
  const selectionEpoch = useRef(0);
  const deleteBusy = useRef(false);
  const deleteFlight = useRef<symbol | null>(null);
  const [pendingDelete, setPendingDelete] = useState<PendingManualUploadDelete | null>(() => readPendingManualUploadDelete(identityScope));
  const accessTokenRef = useRef(accessToken);
  accessTokenRef.current = accessToken;
  const [knowledgeBase, setKnowledgeBase] = useState<CurrentKnowledgeBaseResponse | null>(null);
  const [knowledgeBaseError, setKnowledgeBaseError] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [initialFile, setInitialFile] = useState<File | null>(null);
  const [versionFile, setVersionFile] = useState<File | null>(null);
  const [document, setDocument] = useState<VisibleDocument | null>(null);
  const [operationError, setOperationError] = useState<string | null>(null);
  const [operationNotice, setOperationNotice] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [question, setQuestion] = useState("");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ConversationMessageResponse[]>([]);
  const [asking, setAsking] = useState(false);

  useEffect(() => {
    mounted.current = true;
    selectionEpoch.current += 1;
    readManualUploadSelection(identityScope);
    setDocument(null);
    deleteEpoch.current += 1;
    deleteBusy.current = false;
    deleteFlight.current = null;
    setDeleting(false);
    setPendingDelete(readPendingManualUploadDelete(identityScope));
    return () => {
      selectionEpoch.current += 1;
      deleteEpoch.current += 1;
      deleteFlight.current = null;
      mounted.current = false;
    };
  }, [identityScope]);

  useEffect(() => {
    let active = true;
    deleteEpoch.current += 1;
    setKnowledgeBase(null);
    void getCurrentKnowledgeBase(accessToken)
      .then((value) => {
        if (active && mounted.current) {
          setKnowledgeBase(value);
          setKnowledgeBaseError(null);
        }
      })
      .catch((error: unknown) => {
        if (active && mounted.current) {
          setKnowledgeBase(null);
          setKnowledgeBaseError(
            error instanceof Error ? error.message : "無法取得目前知識庫。",
          );
        }
      });
    return () => {
      active = false;
    };
  }, [accessToken, identityScope]);

  const pollVersion = useCallback(async (
    documentId: string,
    targetVersion: VisibleVersion,
    existingActive: VisibleVersion | null,
  ) => {
    if (!knowledgeBase) return;
    const epoch = selectionEpoch.current;
    const scope = scopeRef.current;
    const deadline = Date.now() + VERSION_POLL_TIMEOUT_MS;
    while (mounted.current && Date.now() < deadline) {
      const result = await getDocumentVersionStatus(
        knowledgeBase.knowledge_base_id,
        documentId,
        targetVersion.documentVersionId,
        accessTokenRef.current,
      );
      if (!mounted.current || selectionEpoch.current !== epoch || scopeRef.current !== scope) return;
      const nextVersion = visibleVersion(result, targetVersion.filename);
      if (result.status === "READY" && result.is_active) {
        setDocument((current) => current === null ? current : {
          ...current,
          title: result.title,
          activeVersion: nextVersion,
          candidateVersion: null,
        });
        setOperationNotice(
          existingActive
            ? `Version ${result.version_number} 已驗證並切換為 Active。`
            : "文件已完成索引、授權檢索與 Citation Mapping 驗證。",
        );
        return;
      }
      if (result.status === "FAILED") {
        setDocument((current) => current === null ? current : {
          ...current,
          activeVersion: existingActive,
          candidateVersion: nextVersion,
        });
        setOperationError(
          existingActive
            ? "新版本建置失敗，原 Active Version 仍可使用。"
            : result.message,
        );
        return;
      }
      setDocument((current) => current === null ? current : {
        ...current,
        candidateVersion: nextVersion,
      });
      await sleep(VERSION_POLL_INTERVAL_MS);
    }
    if (mounted.current) {
      setOperationNotice("文件仍在背景處理，目前未被標示為 FAILED；可繼續檢查狀態。");
    }
  }, [knowledgeBase]);

  // Restore a saved selection once per (identity, knowledge base) per mount. Token renewal re-fetches the
  // knowledge base object; re-running the restore then would bump selectionEpoch, cancel an in-flight
  // version poll and replace the live document view. Identity switches change the key and still restore.
  const knowledgeBaseId = knowledgeBase?.knowledge_base_id ?? null;
  const restoredSelectionKey = useRef<string | null>(null);
  useEffect(() => {
    if (!knowledgeBaseId) return;
    const restoreKey = `${identityScope}\u0000${knowledgeBaseId}`;
    if (restoredSelectionKey.current === restoreKey) return;
    restoredSelectionKey.current = restoreKey;
    const selection = readManualUploadSelection(identityScope);
    if (!selection) return;
    const epoch = ++selectionEpoch.current;
    if (selection.knowledgeBaseId !== knowledgeBaseId) {
      clearManualUploadSelection();
      setDocument(null);
      return;
    }
    let active = true;
    const current = () => active && mounted.current && selectionEpoch.current === epoch
      && scopeRef.current === identityScope;
    let settled = false;
    setDocument(null);
    void getDocumentVersionStatus(selection.knowledgeBaseId, selection.documentId,
      selection.documentVersionId, accessTokenRef.current).then(result => {
      settled = true;
      if (!current()) return;
      if (result.document_id !== selection.documentId || result.document_version_id !== selection.documentVersionId
        || (result.status === "READY" && !result.is_active)) {
        clearManualUploadSelection();
        setOperationNotice("文件狀態已變更，請重新選取文件。");
        return;
      }
      const version = visibleVersion(result, null);
      setDocument({ documentId: result.document_id, title: result.title, lifecycle: "ACTIVE",
        activeVersion: result.status === "READY" && result.is_active ? version : null,
        candidateVersion: result.status === "READY" ? null : version });
    }).catch((error: unknown) => {
      settled = true;
      if (!current()) return;
      if (error instanceof APIError && error.status === 404) clearManualUploadSelection();
      else setOperationError("暫時無法恢復文件狀態，請重新整理後重試。");
    });
    return () => {
      active = false;
      // An interrupted restore (e.g. StrictMode re-mount) must be allowed to run again.
      if (!settled) restoredSelectionKey.current = null;
    };
  }, [knowledgeBaseId, identityScope]);

  const submitInitialUpload = useCallback(async () => {
    if (!knowledgeBase || !initialFile) return;
    if (!ACCEPTED_EXTENSIONS.has(extensionOf(initialFile))) {
      setOperationError("只接受 PDF、DOCX、XLSX 或 PPTX 文件。");
      return;
    }
    setUploading(true);
    const epoch = ++selectionEpoch.current;
    setOperationError(null);
    setOperationNotice(null);
    try {
      const upload = await uploadDocument(
        knowledgeBase.knowledge_base_id,
        initialFile,
        title,
        accessToken,
      );
      if (!mounted.current || selectionEpoch.current !== epoch || scopeRef.current !== identityScope) return;
      saveManualUploadSelection({ operation: "manual-upload-selection", identityScope,
        knowledgeBaseId: knowledgeBase.knowledge_base_id, documentId: upload.document_id,
        documentVersionId: upload.document_version_id });
      const candidate = pendingVersion(upload);
      setDocument({
        documentId: upload.document_id,
        title: title.trim() || upload.original_filename,
        activeVersion: null,
        candidateVersion: candidate,
        lifecycle: "ACTIVE",
      });
      await pollVersion(upload.document_id, candidate, null);
    } catch (error) {
      setOperationError(error instanceof Error ? error.message : "文件上傳失敗。");
    } finally {
      if (mounted.current) setUploading(false);
    }
  }, [accessToken, identityScope, initialFile, knowledgeBase, pollVersion, title]);

  const submitVersionUpload = useCallback(async () => {
    if (!knowledgeBase || !document?.activeVersion || !versionFile) return;
    if (!ACCEPTED_EXTENSIONS.has(extensionOf(versionFile))) {
      setOperationError("只接受 PDF、DOCX、XLSX 或 PPTX 文件。");
      return;
    }
    setUploading(true);
    const epoch = ++selectionEpoch.current;
    setOperationError(null);
    setOperationNotice(null);
    const priorActive = document.activeVersion;
    try {
      const upload = await uploadDocumentVersion(
        knowledgeBase.knowledge_base_id,
        document.documentId,
        versionFile,
        accessToken,
      );
      const candidate = pendingVersion(upload);
      if (!mounted.current || selectionEpoch.current !== epoch || scopeRef.current !== identityScope) return;
      saveManualUploadSelection({ operation: "manual-upload-selection", identityScope,
        knowledgeBaseId: knowledgeBase.knowledge_base_id, documentId: upload.document_id,
        documentVersionId: upload.document_version_id });
      setDocument((current) => current === null ? current : {
        ...current,
        candidateVersion: candidate,
      });
      await pollVersion(upload.document_id, candidate, priorActive);
    } catch (error) {
      setOperationError(error instanceof Error ? error.message : "新版本上傳失敗。");
    } finally {
      if (mounted.current) setUploading(false);
    }
  }, [accessToken, identityScope, document, knowledgeBase, pollVersion, versionFile]);

  const continueVersionPolling = useCallback(async () => {
    if (
      !document
      || document.lifecycle !== "ACTIVE"
      || document.candidateVersion?.status !== "PROCESSING"
    ) return;
    setUploading(true);
    setOperationError(null);
    setOperationNotice(null);
    try {
      await pollVersion(
        document.documentId,
        document.candidateVersion,
        document.activeVersion,
      );
    } catch (error) {
      setOperationError(error instanceof Error ? error.message : "無法繼續確認文件狀態。");
    } finally {
      if (mounted.current) setUploading(false);
    }
  }, [document, pollVersion]);

  const submitQuestion = useCallback(async () => {
    if (!knowledgeBase || !question.trim() || asking) return;
    setAsking(true);
    setOperationError(null);
    try {
      const answer = await queryKnowledgeBase(
        knowledgeBase.knowledge_base_id,
        question.trim(),
        conversationId,
        accessToken,
      );
      const history = await getConversationMessages(answer.conversation_id, accessToken);
      if (mounted.current) {
        setConversationId(answer.conversation_id);
        setMessages(history.messages);
        setQuestion("");
      }
    } catch (error) {
      setOperationError(error instanceof Error ? error.message : "問答服務暫時無法使用。");
    } finally {
      if (mounted.current) setAsking(false);
    }
  }, [accessToken, asking, conversationId, knowledgeBase, question]);

  const deleteDocument = useCallback(async (confirmPending = false) => {
    const cleanupVersion = document?.activeVersion
      ?? (document?.candidateVersion?.status === "FAILED" ? document.candidateVersion : null);
    if (!knowledgeBase || deleteBusy.current) return;
    const pending = confirmPending ? readPendingManualUploadDelete(identityScope) : null;
    if (confirmPending ? !pending || pending.knowledgeBaseId !== knowledgeBase.knowledge_base_id
      : !document || document.lifecycle === "REMOVED" || !cleanupVersion) return;
    const documentId = pending?.documentId ?? document!.documentId;
    const epoch = ++deleteEpoch.current;
    const flight = Symbol("delete-request");
    deleteFlight.current = flight;
    const current = () => mounted.current && deleteEpoch.current === epoch
      && accessTokenRef.current === accessToken && scopeRef.current === identityScope;
    deleteBusy.current = true;
    setDeleting(true);
    setOperationError(null);
    setOperationNotice(null);
    try {
      const result = await deleteManualUploadDocument(
        knowledgeBase.knowledge_base_id,
        documentId,
        accessToken,
        pending?.intent,
      );
      if (!current()) return;
      selectionEpoch.current += 1;
      clearManualUploadSelection();
      clearPendingManualUploadDelete();
      setPendingDelete(null);
      setDocument((visible) => visible === null || visible.documentId !== documentId ? visible : {
        ...visible, lifecycle: result.status === "DELETED" ? "REMOVED" : "DELETING",
      });
      setOperationNotice(pending && !document ? "刪除已受理。" : result.status === "DELETED"
        ? "文件已移除；既有對話保留 Citation Snapshot，新問答不再使用該文件。"
        : "刪除工作仍在背景執行，文件不再接受新操作；可繼續檢查刪除狀態。");
    } catch (error) {
      if (!current()) return;
      if (error instanceof APIError && error.status === 403
        && error.code === "document_cleanup_reauth_required" && error.reauthIntent) {
        try {
          const next: PendingManualUploadDelete = { operation: "manual-upload-delete", identityScope,
            knowledgeBaseId: knowledgeBase.knowledge_base_id, documentId, intent: error.reauthIntent };
          savePendingManualUploadDelete(next);
          setPendingDelete(next);
          await beginLogin({ forceReauthentication: true });
        } catch {
          if (current()) setOperationError("無法開始再登入；請重試或取消待刪除操作。");
        }
      } else setOperationError(error instanceof Error ? error.message : "文件刪除失敗。");
    } finally {
      // Token renewal invalidates business responses, not the submitted request lock.
      if (mounted.current && scopeRef.current === identityScope && deleteFlight.current === flight) {
        deleteFlight.current = null;
        deleteBusy.current = false;
        setDeleting(false);
      }
    }
  }, [accessToken, identityScope, document, knowledgeBase]);

  const shownVersion = document?.candidateVersion ?? document?.activeVersion ?? null;
  const resetBusy = uploading || asking || deleting || deleteBusy.current;
  const canStartNextDocument = document?.lifecycle === "ACTIVE"
    && document.activeVersion?.status === "READY"
    && document.candidateVersion === null
    && pendingDelete === null;
  const canResetDocument = pendingDelete === null && (document?.lifecycle === "REMOVED"
    || (
      document?.lifecycle === "ACTIVE"
      && document.activeVersion === null
      && document?.candidateVersion?.status === "FAILED"
    ));

  const resetDocument = useCallback(() => {
    if (resetBusy || deleteBusy.current || (!canStartNextDocument && !canResetDocument)) return;
    selectionEpoch.current += 1;
    clearManualUploadSelection();
    setDocument(null);
    setTitle("");
    setInitialFile(null);
    setVersionFile(null);
    setOperationError(null);
    setOperationNotice(null);
    setConversationId(null);
    setMessages([]);
    setQuestion("");
  }, [canResetDocument, canStartNextDocument, resetBusy]);

  return (
    <Card className="manual-upload-card" title="Manual Upload Hero Demo">
      <div className="manual-upload-heading">
        <div>
          <Text className="manual-upload-eyebrow">ENTERPRISE KNOWLEDGE</Text>
          <Title level={4}>文件進入、權限問答與可驗證引用</Title>
          <Paragraph type="secondary">
            AI Box 只以 Product READY 狀態與持久化 Citation Snapshot 為準，不顯示 Dify 內部 ID。
          </Paragraph>
        </div>
        <Tag color={knowledgeBase ? "success" : "default"}>
          {knowledgeBase?.status ?? "UNAVAILABLE"}
        </Tag>
      </div>

      {knowledgeBaseError && (
        <Alert type="error" showIcon message="知識庫不可用" description={knowledgeBaseError} />
      )}
      {operationError && (
        <Alert type="error" showIcon message="操作未完成" description={operationError} />
      )}
      {operationNotice && (
        <Alert type="info" showIcon message={operationNotice} />
      )}
      {pendingDelete && knowledgeBase?.knowledge_base_id === pendingDelete.knowledgeBaseId && (
        <Alert type="warning" showIcon message="待確認刪除"
          description={<Space>
            <Text>再登入不會自動刪除文件。請確認原待刪除操作。</Text>
            <Button danger disabled={deleting} loading={deleting} onClick={() => void deleteDocument(true)}>確認刪除</Button>
            <Button disabled={deleting} onClick={() => {
              deleteEpoch.current += 1; deleteBusy.current = false;
              clearPendingManualUploadDelete(); setPendingDelete(null); setDeleting(false);
            }}>取消刪除</Button>
          </Space>} />
      )}

      <Descriptions className="manual-upload-kb" size="small" column={1}>
        <Descriptions.Item label="目前知識庫">
          {knowledgeBase?.name ?? "正在確認 Tenant 的唯一 Active Knowledge Base…"}
        </Descriptions.Item>
      </Descriptions>

      {!document && (
        <div className="manual-upload-form">
          <Input
            aria-label="文件標題"
            placeholder="文件標題（可選）"
            value={title}
            maxLength={500}
            onChange={(event) => setTitle(event.target.value)}
          />
          <input
            aria-label="上傳文件"
            type="file"
            accept=".pdf,.docx,.xlsx,.pptx"
            onChange={(event) => setInitialFile(event.target.files?.[0] ?? null)}
          />
          <Button
            type="primary"
            icon={<FileAddOutlined />}
            disabled={!knowledgeBase || !initialFile}
            loading={uploading}
            onClick={() => void submitInitialUpload()}
          >
            上傳並建立索引
          </Button>
        </div>
      )}

      {document && shownVersion && (
        <div className="manual-upload-document">
          <div className="manual-upload-document-header">
            <div>
              <Text strong>{document.title}</Text>
              <div className="manual-upload-version-line">
                <Tag color={document.lifecycle === "REMOVED" ? "default" : statusColor(shownVersion.status)}>
                  {document.lifecycle === "REMOVED" ? "REMOVED" : shownVersion.status}
                </Tag>
                {shownVersion.versionNumber !== null && (
                  <Text>Version {shownVersion.versionNumber}</Text>
                )}
                {shownVersion.filename && <Text type="secondary">{shownVersion.filename}</Text>}
              </div>
            </div>
            {document.lifecycle === "ACTIVE"
              && (document.activeVersion || document.candidateVersion?.status === "FAILED") && (
              <Button
                danger
                icon={<DeleteOutlined />}
                loading={deleting}
                onClick={() => void deleteDocument()}
              >
                刪除文件
              </Button>
            )}
          </div>
          <Text type="secondary">
            {document.lifecycle === "REMOVED"
              ? "文件已移除，不再用於新問答。"
              : document.lifecycle === "DELETING"
                ? "正在移除文件，請稍候。"
                : shownVersion.message}
          </Text>

          {document.lifecycle === "ACTIVE"
            && document.candidateVersion?.status === "PROCESSING"
            && !uploading && (
            <div className="manual-upload-recovery">
              <Button onClick={() => void continueVersionPolling()}>
                繼續檢查
              </Button>
            </div>
          )}

          {document.lifecycle === "DELETING" && (
            <div className="manual-upload-recovery">
              <Button
                loading={deleting}
                onClick={() => void deleteDocument()}
              >
                繼續檢查刪除狀態
              </Button>
            </div>
          )}

          {document.activeVersion && document.candidateVersion?.status === "FAILED" && (
            <div className="manual-upload-recovery">
              <Text>
                目前仍使用 Version {document.activeVersion.versionNumber ?? "-"}。
              </Text>
              <Button
                onClick={() => {
                  setDocument((current) => current === null ? current : {
                    ...current,
                    candidateVersion: null,
                  });
                  setVersionFile(null);
                  setOperationError(null);
                }}
              >
                保留 Active 並重試
              </Button>
            </div>
          )}

          {canResetDocument && (
            <div className="manual-upload-recovery">
              <Button disabled={resetBusy} onClick={resetDocument}>開始另一份文件</Button>
            </div>
          )}

          {canStartNextDocument && (
            <div className="manual-upload-recovery">
              <Button disabled={resetBusy} onClick={resetDocument}>上傳下一份文件</Button>
            </div>
          )}

          {document.lifecycle === "ACTIVE" && document.activeVersion && !document.candidateVersion && (
            <div className="manual-upload-version-form">
              <input
                aria-label="新版文件"
                type="file"
                accept=".pdf,.docx,.xlsx,.pptx"
                onChange={(event) => setVersionFile(event.target.files?.[0] ?? null)}
              />
              <Button
                disabled={!versionFile}
                loading={uploading}
                onClick={() => void submitVersionUpload()}
              >
                上傳新版本
              </Button>
            </div>
          )}
        </div>
      )}

      <Divider />

      <div className="manual-upload-query">
        <Input.TextArea
          aria-label="問題"
          placeholder="針對已授權文件提問"
          value={question}
          maxLength={250}
          autoSize={{ minRows: 2, maxRows: 5 }}
          onChange={(event) => setQuestion(event.target.value)}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              void submitQuestion();
            }
          }}
        />
        <Button
          type="primary"
          icon={<SendOutlined />}
          disabled={!knowledgeBase || !question.trim()}
          loading={asking}
          onClick={() => void submitQuestion()}
        >
          送出問題
        </Button>
      </div>

      {messages.length > 0 && (
        <div className="manual-upload-thread" aria-label="對話紀錄">
          {messages.map((message) => (
            <article key={message.message_id} className={`manual-upload-message ${message.role.toLowerCase()}`}>
              <Space>
                <Text strong>{message.role === "USER" ? "你" : "AI Box"}</Text>
                {message.answer_status && (
                  <Tag color={message.answer_status === "DENIED" ? "error" : "blue"}>
                    {message.answer_status}
                  </Tag>
                )}
              </Space>
              <Paragraph>{message.content}</Paragraph>
              {message.citations.length > 0 && (
                <div className="manual-upload-citations">
                  {groupCitationsForDisplay(message.citations).map(({ citations }) => (
                    <Tag key={citations[0].citation_id}>
                      {citations.map((citation) => `[E${citation.ordinal}]`).join("、")} · {snapshotTitle(citations[0])} · {citationVersionLabel(citations[0])} · {formatEvidenceLocator(citations[0].locator)}
                    </Tag>
                  ))}
                </div>
              )}
            </article>
          ))}
        </div>
      )}
    </Card>
  );
}
