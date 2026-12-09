export type HealthResponse = {
  status: "HEALTHY" | "DEGRADED";
  checks: Record<string, boolean>;
};

export type DeploymentMode =
  | "CUSTOMER_OWNED_CLOUD_PRIVATE"
  | "ON_SITE";

export type VersionResponse = {
  app_name: string;
  version: string;
  environment: string;
  deployment_mode: DeploymentMode;
};

export type CurrentUserResponse = {
  user_id: string;
  display_name: string;
  tenant_id: string;
  membership_id: string;
  membership_status: string;
  department_id: string | null;
  roles: string[];
  identity_provider: string;
  authentication_assurance: string;
};

export type CurrentTenantResponse = {
  tenant_id: string;
  name: string;
  status: string;
};

export type CurrentKnowledgeBaseResponse = {
  knowledge_base_id: string;
  name: string;
  status: "ACTIVE";
};

export type ManualUploadResponse = {
  document_id: string;
  document_version_id: string;
  uploaded_file_id: string;
  original_filename: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  status: "PROCESSING";
};

export type DocumentVersionStatusResponse = {
  document_id: string;
  document_version_id: string;
  version_number: number;
  title: string;
  status: "PROCESSING" | "READY" | "FAILED";
  is_active: boolean;
  created_at: string;
  active_from: string | null;
  failure_category: "DOCUMENT_UNREADABLE" | "PROCESSING_UNAVAILABLE" | "PROCESSING_FAILED" | null;
  message: string;
};

export type DocumentCleanupResponse = {
  document_id: string;
  status: "DELETING" | "DELETED";
};

export type ConversationAnswerStatus =
  | "ANSWERED"
  | "PARTIAL"
  | "UNVERIFIED"
  | "NO_SOURCE"
  | "TOOL_FAILED"
  | "DENIED"
  | "UNANSWERED";

export type ConversationCitationResponse = {
  citation_id: string;
  ordinal: number;
  document_id: string;
  document_version_id: string;
  source_id: string | null;
  locator: Record<string, unknown>;
  display_snapshot: Record<string, unknown>;
  source_snapshot: Record<string, unknown>;
};

export type ConversationMessageResponse = {
  message_id: string;
  ordinal: number;
  role: "USER" | "ASSISTANT";
  content: string;
  answer_status: ConversationAnswerStatus | null;
  trace_id: string;
  created_at: string;
  citations: ConversationCitationResponse[];
};

export type ConversationQueryResponse = {
  conversation_id: string;
  message_id: string;
  answer_status: ConversationAnswerStatus;
  content: string;
  citations: ConversationCitationResponse[];
  trace_id: string;
};

export type ConversationMessagesResponse = {
  conversation_id: string;
  messages: ConversationMessageResponse[];
  has_more: boolean;
  next_after_ordinal: number | null;
};

export type ModelProviderConfigurationResponse = {
  provider: "OPENAI_COMPATIBLE";
  configured: boolean;
  base_url: string | null;
  model_name: string | null;
  endpoint_model_name: string | null;
  context_size: number | null;
  max_output_tokens: number | null;
  api_key_configured: boolean;
  pending_change: boolean;
  runtime_status: "UNVERIFIED" | "PENDING" | "VALID" | "FAILED";
  last_operation: string | null;
  last_error_code: string | null;
  last_validated_at: string | null;
};

export type ModelProviderConfigurationRequest = {
  base_url: string;
  model_name: string;
  endpoint_model_name: string;
  context_size: number;
  max_output_tokens: number;
  api_key?: string;
};

export type ModelProviderOperationResponse = {
  status: "QUEUED";
  operation_id: string;
};

export type GoogleDriveSourceStatusResponse = {
  configured: boolean;
  source_id: string | null;
  knowledge_base_id: string | null;
  source_type: "GOOGLE_DRIVE";
  source_name: "Google Drive";
  selected_folder_id: string | null;
  credential_configured: boolean;
  sync_status: "NOT_CONFIGURED" | "NEVER_SYNCED" | "HEALTHY" | "DEGRADED" | "AUTH_REQUIRED";
  freshness_status: "UNKNOWN" | "CURRENT" | "STALE";
  sync_generation: number;
  last_successful_sync_at: string | null;
  last_error_code: string | null;
};

export type GoogleDriveSyncOperationResponse = {
  status: "QUEUED";
};

export type GoogleDriveOAuthStartResponse = {
  authorization_url: string;
};

export type NasSmbSourceStatusResponse = {
  configured: boolean;
  source_id: string | null;
  knowledge_base_id: string | null;
  source_type: "NAS_SMB";
  source_name: "NAS / SMB";
  credential_configured: boolean;
  sync_status: "NOT_CONFIGURED" | "NEVER_SYNCED" | "HEALTHY" | "DEGRADED" | "AUTH_REQUIRED";
  freshness_status: "UNKNOWN" | "CURRENT" | "STALE";
  sync_generation: number;
  last_successful_sync_at: string | null;
  last_error_code: string | null;
};

export type NasSmbSourceConfigurationRequest = {
  knowledge_base_id: string;
  password: string;
};

export type NasSmbSyncOperationResponse = {
  status: "QUEUED";
};

export type TenantAdminEnrollmentClaimRequest = {
  invitation_id: string;
  claim_token: string;
};

export type TenantAdminEnrollmentClaimResponse = {
  status: "ENROLLED";
};

export type LineAccountLinkBootstrapResponse = {
  status: "BOOTSTRAPPED";
  flow_id: string;
};

export type LineAccountLinkV1InspectionResponse = {
  status: "READY";
  expires_at: string;
};

export type LineAccountLinkV2Status =
  | "READY"
  | "ISSUING"
  | "WAITING_LINE"
  | "COMPLETED"
  | "CANCELLED"
  | "EXPIRED"
  | "PROVIDER_REJECTED"
  | "UNKNOWN"
  | "UNAVAILABLE";

export type LineAccountLinkV2DeadlineKind =
  | "HUMAN"
  | "PROVIDER_COMPLETION"
  | "RESULT_ACCESS"
  | "NONE";

export type LineAccountLinkV2InspectionResponse = {
  version: "V2";
  status: LineAccountLinkV2Status;
  server_time: string;
  deadline_kind: LineAccountLinkV2DeadlineKind;
  expires_at: string | null;
  can_confirm: boolean;
  can_cancel: boolean;
  can_redirect: boolean;
};

export type LineAccountLinkInspectionResponse =
  | LineAccountLinkV1InspectionResponse
  | LineAccountLinkV2InspectionResponse;

export type LineIdentityLinkStatusResponse = {
  linked: boolean;
};

export class APIError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly reauthIntent: string | null;

  constructor(status: number, message: string, code: string | null = null, reauthIntent: string | null = null) {
    super(message);
    this.status = status;
    this.code = code;
    this.reauthIntent = reauthIntent;
  }
}

export type ArtifactDownload = {
  bytes: Uint8Array;
  filename: string;
  mediaType: "application/zip" | "application/json";
  sha256: string;
};

type ArtifactDownloadAdapter = {
  createObjectURL: (blob: Blob) => string;
  clickDownload: (url: string, filename: string) => void;
  revokeObjectURL: (url: string) => void;
};

type ArtifactDownloadSpec = {
  filename: string;
  mediaType: ArtifactDownload["mediaType"];
};

const CUSTOMER_DATA_EXPORT_SPEC: ArtifactDownloadSpec = {
  filename: "aibox-customer-data-export-v1.zip",
  mediaType: "application/zip",
};

const USAGE_EVIDENCE_SPEC: ArtifactDownloadSpec = {
  filename: "aibox-usage-evidence-v1.json",
  mediaType: "application/json",
};

const ERROR_CODE_PATTERN = /^[A-Za-z0-9_.-]{1,128}$/;

function boundedMessage(value: unknown): string | null {
  if (typeof value !== "string" || value.length < 1 || value.length > 512) {
    return null;
  }
  for (const character of value) {
    const code = character.codePointAt(0) ?? 0;
    if (code < 0x20 || code === 0x7f) {
      return null;
    }
  }
  return value;
}

export async function readAPIError(response: Response): Promise<APIError> {
  const fallback = `AI Box request failed (${response.status})`;
  try {
    const raw = await response.text();
    if (raw.length < 1 || raw.length > 2_048) {
      return new APIError(response.status, fallback);
    }
    const payload = JSON.parse(raw) as unknown;
    if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
      return new APIError(response.status, fallback);
    }
    const detail = (payload as Record<string, unknown>).detail;
    const directMessage = boundedMessage(detail);
    if (directMessage !== null) {
      return new APIError(response.status, directMessage);
    }
    if (typeof detail !== "object" || detail === null || Array.isArray(detail)) {
      return new APIError(response.status, fallback);
    }
    const detailRecord = detail as Record<string, unknown>;
    const code = typeof detailRecord.code === "string"
      && ERROR_CODE_PATTERN.test(detailRecord.code)
      ? detailRecord.code
      : null;
    const message = boundedMessage(detailRecord.message);
    if (code === null || message === null) {
      return new APIError(response.status, fallback);
    }
    return new APIError(response.status, message, code);
  } catch {
    return new APIError(response.status, fallback);
  }
}

export type ConfirmTransportResult =
  | { kind: "response"; status: number }
  | { kind: "network-error" };

export function confirmRedirectDisposition(
  result: ConfirmTransportResult,
  version: "V1" | "V2" = "V1",
): "submit" | "inspect" | "stay" {
  if (version === "V2") {
    return result.kind === "network-error"
      || result.status === 204
      || result.status === 409
      ? "inspect"
      : "stay";
  }
  if (result.kind === "network-error") {
    return "submit";
  }
  return result.status === 204 || result.status === 409 ? "submit" : "stay";
}

export async function apiGet<T>(path: string, accessToken?: string): Promise<T> {
  const headers = new Headers();
  if (accessToken) {
    headers.set("Authorization", `Bearer ${accessToken}`);
  }

  const response = await fetch(path, { headers });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  return (await response.json()) as T;
}

export type SecurityEventItem = {
  event_id: string;
  user_id: string | null;
  user_display_name: string | null;
  channel: string;
  occurred_at: string;
  resource_class: string;
  requested_scope: string;
  sensitivity: string;
  decision: "DENIED";
  count: 1;
  severity: string;
  trace_id: string | null;
};

export function getSecurityEvents(accessToken: string): Promise<{
  events: SecurityEventItem[];
  has_more: boolean;
}> {
  return apiGet("/api/v1/admin/security/events?limit=50", accessToken);
}

function artifactDownloadError(status: number): APIError {
  if (status === 401) {
    return new APIError(status, "登入狀態已失效，請重新登入後再試。");
  }
  if (status === 403) {
    return new APIError(status, "你沒有產生此項資料的管理權限。");
  }
  if (status === 400 || status === 422) {
    return new APIError(status, "使用期間無效，請確認起訖時間後再試。");
  }
  if (status === 503) {
    return new APIError(status, "資料目前無法產生，請稍後重新操作。");
  }
  return new APIError(status, "資料下載未完成，請稍後重新操作。");
}

function exactAttachmentFilename(value: string | null): string | null {
  if (value === null) return null;
  const match = /^attachment; filename="([^"\\\r\n]+)"$/u.exec(value);
  return match?.[1] ?? null;
}

async function sha256Hex(bytes: Uint8Array): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (value) => (
    value.toString(16).padStart(2, "0")
  )).join("");
}

async function requestArtifactDownload(
  path: string,
  accessToken: string,
  spec: ArtifactDownloadSpec,
  signal?: AbortSignal,
  reauthIntent?: string,
): Promise<ArtifactDownload> {
  const headers = new Headers({ Authorization: `Bearer ${accessToken}` });
  if (reauthIntent !== undefined) {
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu.test(reauthIntent)) {
      throw new APIError(400, "匯出驗證已失效，請重新操作。");
    }
    headers.set("X-AIBox-Reauth-Intent", reauthIntent);
  }
  const response = await fetch(path, {
    method: "POST",
    headers,
    signal,
  });
  if (!response.ok) {
    if (path === "/api/v1/admin/exports/customer-data" && response.status === 403) {
      const intent = response.headers.get("X-AIBox-Reauth-Intent");
      if (intent && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu.test(intent)) {
        const payload = await response.json().catch(() => null);
        if (payload?.detail === "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED") {
          throw new APIError(403, "請重新登入以確認這次客戶資料匯出。",
            "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED", intent);
        }
      }
    }
    throw artifactDownloadError(response.status);
  }

  const mediaType = response.headers.get("Content-Type")?.split(";", 1)[0].trim();
  const filename = exactAttachmentFilename(response.headers.get("Content-Disposition"));
  if (mediaType !== spec.mediaType || filename !== spec.filename) {
    throw new APIError(502, "下載檔案驗證失敗，未保存回應內容。");
  }

  const bytes = new Uint8Array(await response.arrayBuffer());
  const declaredLength = response.headers.get("Content-Length");
  const contentEncoding = response.headers.get("Content-Encoding");
  if (
    bytes.byteLength < 1
    || (
      declaredLength !== null
      && contentEncoding === null
      && (!/^\d+$/u.test(declaredLength) || Number(declaredLength) !== bytes.byteLength)
    )
  ) {
    throw new APIError(502, "下載檔案驗證失敗，未保存回應內容。");
  }

  return {
    bytes,
    filename: spec.filename,
    mediaType: spec.mediaType,
    sha256: await sha256Hex(bytes),
  };
}

export function downloadCustomerDataExport(
  accessToken: string,
  signal?: AbortSignal,
  reauthIntent?: string,
): Promise<ArtifactDownload> {
  return requestArtifactDownload(
    "/api/v1/admin/exports/customer-data",
    accessToken,
    CUSTOMER_DATA_EXPORT_SPEC,
    signal,
    reauthIntent,
  );
}

export function downloadUsageEvidence(
  periodStart: string,
  periodEnd: string,
  accessToken: string,
  signal?: AbortSignal,
): Promise<ArtifactDownload> {
  const search = new URLSearchParams({
    period_start: periodStart,
    period_end: periodEnd,
  });
  return requestArtifactDownload(
    `/api/v1/admin/reports/usage-evidence?${search.toString()}`,
    accessToken,
    USAGE_EVIDENCE_SPEC,
    signal,
  );
}

function defaultDownloadAdapter(): ArtifactDownloadAdapter {
  return {
    createObjectURL: (blob) => URL.createObjectURL(blob),
    clickDownload: (url, filename) => {
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      anchor.rel = "noopener";
      anchor.style.display = "none";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
    },
    revokeObjectURL: (url) => URL.revokeObjectURL(url),
  };
}

export function deliverArtifactDownload(
  artifact: ArtifactDownload,
  adapter: ArtifactDownloadAdapter = defaultDownloadAdapter(),
): void {
  const blob = new Blob([artifact.bytes.slice().buffer], { type: artifact.mediaType });
  const url = adapter.createObjectURL(blob);
  try {
    adapter.clickDownload(url, artifact.filename);
  } finally {
    adapter.revokeObjectURL(url);
  }
}

async function authenticatedRequest<T>(
  path: string,
  accessToken: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${accessToken}`);
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  return (await response.json()) as T;
}

export function getCurrentKnowledgeBase(
  accessToken: string,
): Promise<CurrentKnowledgeBaseResponse> {
  return authenticatedRequest("/api/v1/knowledge-bases/current", accessToken);
}

export type ReminderMode = "ONCE" | "DAILY" | "WEEKLY" | "MONTHLY" | "CRON";
export type ReminderCreateRequest = { reminder_text: string; timezone: string } & (
  | { mode?: "ONCE"; scheduled_for: string }
  | { mode: "DAILY"; local_time: string }
  | { mode: "WEEKLY"; local_time: string; weekday: number }
  | { mode: "MONTHLY"; local_time: string; monthday: number }
  | { mode: "CRON"; cron_expression: string }
);
export type ReminderResponse = {
  reminder_id: string;
  reminder_text: string;
  timezone: string;
  scheduled_for: string;
  status: "SCHEDULED" | "COMPLETED";
  created_at: string;
  updated_at: string;
  // Optional only for read compatibility with the existing ONCE deployment.
  mode?: ReminderMode;
  local_time?: string | null;
  weekday?: number | null;
  monthday?: number | null;
  cron_expression?: string | null;
  next_run_at?: string | null;
  enabled?: boolean;
};
export type ReminderRunResponse = {
  run_id: string;
  reminder_id: string;
  trigger: "SCHEDULED" | "MANUAL";
  status: "PENDING" | "SUCCEEDED" | "FAILED";
  scheduled_for: string;
  started_at: string | null;
  finished_at: string | null;
  execution_attempt: number;
  error_code: string | null;
};
export function listReminders(accessToken: string): Promise<ReminderResponse[]> {
  return authenticatedRequest("/api/v1/reminders", accessToken);
}
export function createReminder(request: ReminderCreateRequest, accessToken: string): Promise<ReminderResponse> {
  return authenticatedRequest("/api/v1/reminders", accessToken, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
  });
}
export function getReminderRuns(reminderId: string, accessToken: string): Promise<ReminderRunResponse[]> {
  return authenticatedRequest(`/api/v1/reminders/${encodeURIComponent(reminderId)}/runs`, accessToken);
}
export function setReminderEnabled(reminderId: string, enabled: boolean, accessToken: string): Promise<ReminderResponse> {
  return authenticatedRequest(`/api/v1/reminders/${encodeURIComponent(reminderId)}/enabled`, accessToken, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled }),
  });
}
export function runReminderNow(reminderId: string, key: string, accessToken: string): Promise<ReminderRunResponse> {
  return authenticatedRequest(`/api/v1/reminders/${encodeURIComponent(reminderId)}/run-now`, accessToken, {
    method: "POST", headers: { "Idempotency-Key": key },
  });
}

export function uploadDocument(
  knowledgeBaseId: string,
  file: File,
  title: string,
  accessToken: string,
): Promise<ManualUploadResponse> {
  const body = new FormData();
  body.set("file", file);
  if (title.trim()) {
    body.set("title", title.trim());
  }
  return authenticatedRequest(
    `/api/v1/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/documents/uploads`,
    accessToken,
    { method: "POST", body },
  );
}

export function uploadDocumentVersion(
  knowledgeBaseId: string,
  documentId: string,
  file: File,
  accessToken: string,
): Promise<ManualUploadResponse> {
  const body = new FormData();
  body.set("file", file);
  return authenticatedRequest(
    `/api/v1/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/documents/${encodeURIComponent(documentId)}/versions/uploads`,
    accessToken,
    { method: "POST", body },
  );
}

export function getDocumentVersionStatus(
  knowledgeBaseId: string,
  documentId: string,
  documentVersionId: string,
  accessToken: string,
): Promise<DocumentVersionStatusResponse> {
  return authenticatedRequest(
    `/api/v1/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/documents/${encodeURIComponent(documentId)}/versions/${encodeURIComponent(documentVersionId)}`,
    accessToken,
  );
}

export function queryKnowledgeBase(
  knowledgeBaseId: string,
  question: string,
  conversationId: string | null,
  accessToken: string,
): Promise<ConversationQueryResponse> {
  const payload: Record<string, string> = {
    knowledge_base_id: knowledgeBaseId,
    question,
  };
  if (conversationId !== null) {
    payload.conversation_id = conversationId;
  }
  return authenticatedRequest("/api/v1/chat/query", accessToken, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function getConversationMessages(
  conversationId: string,
  accessToken: string,
): Promise<ConversationMessagesResponse> {
  return authenticatedRequest(
    `/api/v1/conversations/${encodeURIComponent(conversationId)}/messages?after_ordinal=0&limit=50`,
    accessToken,
  );
}

export async function deleteManualUploadDocument(
  knowledgeBaseId: string,
  documentId: string,
  accessToken: string,
  reauthIntent?: string,
): Promise<DocumentCleanupResponse> {
  const headers = new Headers({ Authorization: `Bearer ${accessToken}` });
  const validIntent = (value: string) => /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu.test(value);
  if (reauthIntent !== undefined) {
    if (!validIntent(reauthIntent)) throw new APIError(400, "刪除驗證已失效，請重新操作。");
    headers.set("X-AIBox-Reauth-Intent", reauthIntent);
  }
  const response = await fetch(
    `/api/v1/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/documents/${encodeURIComponent(documentId)}`,
    { method: "DELETE", headers },
  );
  if (!response.ok) {
    const intent = response.headers.get("X-AIBox-Reauth-Intent");
    const error = await readAPIError(response);
    if (response.status === 403 && error.code === "document_cleanup_reauth_required"
      && intent !== null && validIntent(intent)) {
      throw new APIError(403, "請重新登入，確認後再刪除文件。", error.code, intent);
    }
    const message = response.status === 403 ? "無權刪除文件。"
      : response.status === 404 ? "找不到可刪除的文件。"
      : response.status === 409 ? "文件目前無法刪除，請確認保留條件。"
      : "文件刪除暫時無法使用，請稍後再試。";
    throw new APIError(response.status, message);
  }
  return await response.json() as DocumentCleanupResponse;
}

async function modelProviderRequest<T>(
  path: string,
  accessToken: string,
  method: "GET" | "PUT" | "POST",
  payload?: ModelProviderConfigurationRequest,
): Promise<T> {
  const headers = new Headers({ Authorization: `Bearer ${accessToken}` });
  if (payload !== undefined) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(path, {
    method,
    headers,
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  return (await response.json()) as T;
}

export function getModelProviderConfiguration(
  accessToken: string,
): Promise<ModelProviderConfigurationResponse> {
  return modelProviderRequest("/api/v1/admin/model-provider", accessToken, "GET");
}

export function updateModelProviderConfiguration(
  payload: ModelProviderConfigurationRequest,
  accessToken: string,
): Promise<ModelProviderOperationResponse> {
  return modelProviderRequest("/api/v1/admin/model-provider", accessToken, "PUT", payload);
}

export function validateModelProvider(
  accessToken: string,
): Promise<ModelProviderOperationResponse> {
  return modelProviderRequest("/api/v1/admin/model-provider/validate", accessToken, "POST");
}

export function rebindModelProvider(
  accessToken: string,
): Promise<ModelProviderOperationResponse> {
  return modelProviderRequest("/api/v1/admin/model-provider/rebind", accessToken, "POST");
}

export function getGoogleDriveSourceStatus(
  accessToken: string,
): Promise<GoogleDriveSourceStatusResponse> {
  return authenticatedRequest(
    "/api/v1/knowledge-sources/google-drive/status",
    accessToken,
  );
}

export function syncGoogleDriveSourceOnce(
  accessToken: string,
): Promise<GoogleDriveSyncOperationResponse> {
  return authenticatedRequest(
    "/api/v1/knowledge-sources/google-drive/sync",
    accessToken,
    { method: "POST" },
  );
}

export function startGoogleDriveOAuth(
  accessToken: string,
  selectedFolderId?: string,
): Promise<GoogleDriveOAuthStartResponse> {
  const body = selectedFolderId === undefined
    ? {}
    : { selected_folder_id: selectedFolderId };
  return authenticatedRequest(
    "/api/v1/knowledge-sources/google-drive/oauth/start",
    accessToken,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

export function finalizeGoogleDriveOAuth(
  accessToken: string,
): Promise<GoogleDriveSourceStatusResponse> {
  return authenticatedRequest(
    "/api/v1/knowledge-sources/google-drive/oauth/finalize",
    accessToken,
    { method: "POST" },
  );
}

export function getNasSmbSourceStatus(
  accessToken: string,
): Promise<NasSmbSourceStatusResponse> {
  return authenticatedRequest(
    "/api/v1/admin/knowledge-sources/nas-smb",
    accessToken,
  );
}

export type NasAclSubject = {
  subject_type: "MEMBERSHIP" | "DEPARTMENT" | "ROLE";
  subject_id: string;
};
export type NasAclPolicy = {
  policy_id: string;
  policy_version: number;
  status: "DRAFT" | "ACTIVE" | "SUPERSEDED" | "REVOKED";
  subjects: NasAclSubject[];
};
export type NasAclResponse = {
  source_id: string;
  expected_version: number;
  effective: NasAclPolicy | null;
  draft: NasAclPolicy | null;
  catalog: Array<NasAclSubject & { display_name: string }>;
  catalog_truncated: boolean;
  legacy_unclassified_grant_count: number;
  requires_legacy_resolution: boolean;
};

const NAS_ACL_PATH = "/api/v1/admin/knowledge-sources/nas-smb/acl-policy";
export function getNasAclPolicy(accessToken: string): Promise<NasAclResponse> {
  return authenticatedRequest(NAS_ACL_PATH, accessToken);
}
export function mutateNasAclPolicy(
  operation: "draft" | "activate" | "revoke",
  payload: { expected_version: number; subjects?: NasAclSubject[]; legacy_resolution?: string },
  accessToken: string,
): Promise<NasAclResponse> {
  return authenticatedRequest(operation === "draft" ? NAS_ACL_PATH : `${NAS_ACL_PATH}/${operation}`,
    accessToken, { method: operation === "draft" ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
}

export function createNasSmbSourceConfiguration(
  payload: NasSmbSourceConfigurationRequest,
  accessToken: string,
): Promise<NasSmbSourceStatusResponse> {
  return authenticatedRequest(
    "/api/v1/admin/knowledge-sources/nas-smb",
    accessToken,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}

export function syncNasSmbSourceOnce(
  accessToken: string,
): Promise<NasSmbSyncOperationResponse> {
  return authenticatedRequest(
    "/api/v1/admin/knowledge-sources/nas-smb/sync",
    accessToken,
    { method: "POST" },
  );
}

export async function claimTenantAdminEnrollment(
  payload: TenantAdminEnrollmentClaimRequest,
  accessToken: string,
): Promise<TenantAdminEnrollmentClaimResponse> {
  const response = await fetch("/api/v1/identity/tenant-admin-enrollment/claim", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${accessToken}`,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  return (await response.json()) as TenantAdminEnrollmentClaimResponse;
}

const LINE_ACCOUNT_LINK_HANDOFF_PATH = "/api/v1/integrations/line/account-links/handoff";
const LINE_ACCOUNT_LINK_CONFIRM_PATH = "/api/v1/integrations/line/account-links/confirm";
const UTC_SECOND_PATTERN = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/u;
const UTC_MICROSECOND_PATTERN = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/u;

function hasExactKeys(value: Record<string, unknown>, expected: readonly string[]): boolean {
  const actual = Object.keys(value).sort();
  const sortedExpected = [...expected].sort();
  return actual.length === expected.length
    && actual.every((key, index) => key === sortedExpected[index]);
}

function isExactUTC(value: unknown, microseconds: boolean): value is string {
  if (
    typeof value !== "string"
    || !(microseconds ? UTC_MICROSECOND_PATTERN : UTC_SECOND_PATTERN).test(value)
  ) {
    return false;
  }
  const millisecondWire = microseconds
    ? `${value.slice(0, 23)}Z`
    : `${value.slice(0, 19)}.000Z`;
  const parsed = new Date(millisecondWire);
  return Number.isFinite(parsed.valueOf()) && parsed.toISOString() === millisecondWire;
}

function hasNoActions(value: Record<string, unknown>): boolean {
  return value.can_confirm === false
    && value.can_cancel === false
    && value.can_redirect === false;
}

function hasV2StatusContract(value: Record<string, unknown>): boolean {
  const expires = value.expires_at;
  const timed = typeof expires === "string" && isExactUTC(expires, true);
  switch (value.status) {
    case "READY":
      return value.deadline_kind === "HUMAN"
        && timed
        && value.can_confirm === true
        && value.can_cancel === true
        && value.can_redirect === false;
    case "ISSUING":
      return value.deadline_kind === "RESULT_ACCESS" && timed && hasNoActions(value);
    case "WAITING_LINE":
      return value.deadline_kind === "PROVIDER_COMPLETION"
        && timed
        && value.can_confirm === false
        && value.can_cancel === false
        && typeof value.can_redirect === "boolean";
    case "COMPLETED":
    case "CANCELLED":
    case "PROVIDER_REJECTED":
    case "UNKNOWN":
      return value.deadline_kind === "RESULT_ACCESS" && timed && hasNoActions(value);
    case "EXPIRED":
      return (value.deadline_kind === "HUMAN" || value.deadline_kind === "PROVIDER_COMPLETION")
        && timed
        && hasNoActions(value);
    case "UNAVAILABLE":
      return (
        (value.deadline_kind === "NONE" && expires === null)
        || (value.deadline_kind === "RESULT_ACCESS" && timed)
      ) && hasNoActions(value);
    default:
      return false;
  }
}

function parseLineAccountLinkInspectionResponse(
  payload: unknown,
): LineAccountLinkInspectionResponse {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
    throw new APIError(502, "無法驗證伺服器回傳的 LINE 連結狀態。");
  }
  const value = payload as Record<string, unknown>;
  if (
    hasExactKeys(value, ["status", "expires_at"])
    && value.status === "READY"
    && isExactUTC(value.expires_at, false)
  ) {
    return value as LineAccountLinkV1InspectionResponse;
  }
  if (
    hasExactKeys(value, [
      "version", "status", "server_time", "deadline_kind", "expires_at",
      "can_confirm", "can_cancel", "can_redirect",
    ])
    && value.version === "V2"
    && isExactUTC(value.server_time, true)
    && hasV2StatusContract(value)
  ) {
    return value as LineAccountLinkV2InspectionResponse;
  }
  throw new APIError(502, "無法驗證伺服器回傳的 LINE 連結狀態。");
}

export async function bootstrapLineAccountLink(
  handoff: string,
): Promise<LineAccountLinkBootstrapResponse> {
  const response = await fetch(LINE_ACCOUNT_LINK_HANDOFF_PATH, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ handoff }),
  });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  return (await response.json()) as LineAccountLinkBootstrapResponse;
}

export async function inspectLineAccountLink(
  flowId: string,
  accessToken: string,
): Promise<LineAccountLinkInspectionResponse> {
  const response = await fetch(LINE_ACCOUNT_LINK_HANDOFF_PATH, {
    method: "GET",
    credentials: "same-origin",
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "X-AIBox-Link-Flow": flowId,
    },
  });
  if (!response.ok) {
    throw await readAPIError(response);
  }
  try {
    return parseLineAccountLinkInspectionResponse(await response.json());
  } catch (error) {
    if (error instanceof APIError) {
      throw error;
    }
    throw new APIError(502, "無法驗證伺服器回傳的 LINE 連結狀態。");
  }
}

export async function cancelLineAccountLink(flowId: string): Promise<void> {
  const response = await fetch(LINE_ACCOUNT_LINK_HANDOFF_PATH, {
    method: "DELETE",
    credentials: "same-origin",
    headers: { "X-AIBox-Link-Flow": flowId },
  });
  if (response.status !== 204) {
    throw await readAPIError(response);
  }
}

export type LineAccountLinkDirectCompletion = {
  version: "V3";
  status: "COMPLETED";
  account_display_name: string;
};

export async function confirmLineAccountLink(
  flowId: string,
  accessToken: string,
  protocol: "V1" | "V2" | "V3" = "V1",
): Promise<void | LineAccountLinkDirectCompletion> {
  const response = await fetch(LINE_ACCOUNT_LINK_CONFIRM_PATH, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "X-AIBox-Link-Flow": flowId,
      "X-AIBox-Link-Confirm": "1",
    },
  });
  if (protocol === "V3") {
    if (response.status !== 200) {
      throw await readAPIError(response);
    }
    try {
      const value = await response.json();
      if (
        value === null || typeof value !== "object" || Array.isArray(value)
        || Object.keys(value).sort().join(",") !== "account_display_name,status,version"
        || value.version !== "V3" || value.status !== "COMPLETED"
        || typeof value.account_display_name !== "string"
        || value.account_display_name.trim().length === 0
      ) {
        throw new Error("Invalid completion response");
      }
      return value as LineAccountLinkDirectCompletion;
    } catch {
      throw new APIError(502, "伺服器完成結果無法驗證，請回到 LINE 重新開始。");
    }
  }
  if (response.status !== 204) {
    throw await readAPIError(response);
  }
}

export function getLineIdentityLinkStatus(
  accessToken: string,
): Promise<LineIdentityLinkStatusResponse> {
  return authenticatedRequest("/api/v1/identity/line-link", accessToken);
}

export async function deleteLineIdentityLink(accessToken: string): Promise<void> {
  const response = await fetch("/api/v1/identity/line-link", {
    method: "DELETE",
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  if (response.status !== 204) {
    throw await readAPIError(response);
  }
}
