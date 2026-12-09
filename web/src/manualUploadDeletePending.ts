export const PENDING_DELETE_KEY = "aibox.manual-upload-delete.pending.v1";
export type PendingManualUploadDelete = {
  operation: "manual-upload-delete";
  identityScope: string;
  knowledgeBaseId: string;
  documentId: string;
  intent: string;
};
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu;
export function clearPendingManualUploadDelete(): void {
  try { window.sessionStorage.removeItem(PENDING_DELETE_KEY); } catch { /* unavailable storage */ }
}
export function readPendingManualUploadDelete(identityScope: string): PendingManualUploadDelete | null {
  try {
    const raw = window.sessionStorage.getItem(PENDING_DELETE_KEY);
    if (raw === null) return null;
    const value = JSON.parse(raw);
    if (value?.operation === "manual-upload-delete" && value.identityScope === identityScope
      && identityScope.split(":").length === 3 && identityScope.split(":").every(id => uuid.test(id))
      && [value.knowledgeBaseId, value.documentId, value.intent].every(id => typeof id === "string" && uuid.test(id))
      && Object.keys(value).sort().join(",") === "documentId,identityScope,intent,knowledgeBaseId,operation") return value;
  } catch { /* invalid or unavailable storage */ }
  clearPendingManualUploadDelete();
  return null;
}
export function savePendingManualUploadDelete(value: PendingManualUploadDelete): void {
  window.sessionStorage.setItem(PENDING_DELETE_KEY, JSON.stringify({
    operation: "manual-upload-delete", identityScope: value.identityScope,
    knowledgeBaseId: value.knowledgeBaseId, documentId: value.documentId, intent: value.intent,
  }));
}
