export const MANUAL_UPLOAD_SELECTION_KEY = "aibox.manual-upload-selection.v1";
export type ManualUploadSelection = {
  operation: "manual-upload-selection";
  identityScope: string;
  knowledgeBaseId: string;
  documentId: string;
  documentVersionId: string;
};
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu;
export function clearManualUploadSelection(): void {
  try { window.sessionStorage.removeItem(MANUAL_UPLOAD_SELECTION_KEY); } catch { /* storage unavailable */ }
}
export function readManualUploadSelection(identityScope: string): ManualUploadSelection | null {
  try {
    const raw = window.sessionStorage.getItem(MANUAL_UPLOAD_SELECTION_KEY);
    if (raw === null) return null;
    const value = JSON.parse(raw);
    if (value?.operation === "manual-upload-selection" && value.identityScope === identityScope
      && identityScope.split(":").length === 3 && identityScope.split(":").every(id => uuid.test(id))
      && [value.knowledgeBaseId, value.documentId, value.documentVersionId].every(id => typeof id === "string" && uuid.test(id))
      && Object.keys(value).sort().join(",") === "documentId,documentVersionId,identityScope,knowledgeBaseId,operation") return value;
  } catch { /* invalid or unavailable storage */ }
  clearManualUploadSelection();
  return null;
}
export function saveManualUploadSelection(value: ManualUploadSelection): void {
  try {
    window.sessionStorage.setItem(MANUAL_UPLOAD_SELECTION_KEY, JSON.stringify({
      operation: "manual-upload-selection", identityScope: value.identityScope,
      knowledgeBaseId: value.knowledgeBaseId, documentId: value.documentId,
      documentVersionId: value.documentVersionId,
    }));
  } catch { /* upload remains usable when storage is unavailable */ }
}
