export const PENDING_EXPORT_KEY = "aibox.customer-export.pending.v1";

export function clearPendingCustomerExport(): void {
  try {
    window.sessionStorage.removeItem(PENDING_EXPORT_KEY);
  } catch {
    // Storage failure must not prevent logout; the backend still validates proof.
  }
}
