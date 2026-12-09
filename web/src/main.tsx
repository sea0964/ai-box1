import {
  clearFlowId,
  coordinatePreReactEntry,
  storeFlowId,
} from "./lineAccountLinkEntry";

const oidcAuthority =
  import.meta.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
const expectedOrigin = import.meta.env.VITE_AI_BOX_PUBLIC_ORIGIN ?? window.location.origin;

const entry = coordinatePreReactEntry({
  location: window.location,
  history: window.history,
  oidcAuthority,
  expectedOrigin,
});

void startAfterSynchronousScrub();

async function startAfterSynchronousScrub(): Promise<void> {
  if (entry.kind === "callback") {
    if (entry.callbackUrl === null) {
      clearFlowId(window.sessionStorage);
      window.location.replace("/");
      return;
    }
    try {
      const { completeLogin } = await import("./auth");
      const destination = await completeLogin(entry.callbackUrl);
      window.location.replace(destination);
    } catch {
      clearFlowId(window.sessionStorage);
      window.location.replace("/");
    }
    return;
  }

  let initialError: string | null = null;
  if (entry.kind === "line-account-link") {
    let capturedHandoff = entry.handoff;
    entry.handoff = null;
    if (capturedHandoff !== null) {
      try {
        const { bootstrapLineAccountLink } = await import("./api");
        const result = await bootstrapLineAccountLink(capturedHandoff);
        if (result.status !== "BOOTSTRAPPED") {
          throw new Error("Invalid bootstrap response");
        }
        storeFlowId(window.sessionStorage, result.flow_id);
      } catch {
        clearFlowId(window.sessionStorage);
        initialError = "安全連結無法建立，請回到 LINE 重新點選帳號連結。";
      } finally {
        capturedHandoff = null;
      }
    } else if (entry.invalidEntry) {
      clearFlowId(window.sessionStorage);
      initialError = "這個帳號連結入口無效，請回到 LINE 重新開始。";
    }
  }

  const { renderApplication } = await import("./appBootstrap");
  renderApplication(initialError);
}
