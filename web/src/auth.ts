import { UserManager, WebStorageStateStore } from "oidc-client-ts";

import {
  FLOW_MARKER,
  classifyCallbackState,
  clearFlowId,
  isFlowId,
  readFlowId,
} from "./lineAccountLinkEntry";
import { createAuthRenewalController } from "./authRenewal";
import { clearPendingCustomerExport } from "./customerExportPending";
import { clearPendingManualUploadDelete } from "./manualUploadDeletePending";
import { clearManualUploadSelection } from "./manualUploadSelection";

export const oidcAuthority =
  import.meta.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8081/realms/aibox";
const clientId = import.meta.env.VITE_OIDC_CLIENT_ID ?? "ai-box-web";
const publicOrigin = import.meta.env.VITE_AI_BOX_PUBLIC_ORIGIN ?? window.location.origin;

export const userManager = new UserManager({
  authority: oidcAuthority,
  client_id: clientId,
  redirect_uri: `${publicOrigin}/auth/callback`,
  post_logout_redirect_uri: publicOrigin,
  response_type: "code",
  scope: "openid profile email",
  automaticSilentRenew: false,
  accessTokenExpiringNotificationTimeInSeconds: 60,
  silentRequestTimeoutInSeconds: 10,
  loadUserInfo: true,
  stateStore: new WebStorageStateStore({ store: window.sessionStorage }),
  userStore: new WebStorageStateStore({ store: window.sessionStorage }),
});

export const authRenewalController = createAuthRenewalController(userManager);
authRenewalController.start();

export async function beginLogin(
  { forceReauthentication = false }: { forceReauthentication?: boolean } = {},
): Promise<void> {
  await userManager.signinRedirect(
    forceReauthentication ? { prompt: "login" } : undefined,
  );
}

export async function beginLineAccountLinkLogin(
  flowId: string,
  { forceReauthentication = false }: { forceReauthentication?: boolean } = {},
): Promise<void> {
  if (!isFlowId(flowId) || readFlowId(window.sessionStorage) !== flowId) {
    throw new Error("LINE account-link flow is unavailable");
  }
  if (forceReauthentication) {
    authRenewalController.syncUser(null);
    await userManager.removeUser();
  }
  await userManager.signinRedirect({
    ...(forceReauthentication ? { prompt: "login" } : {}),
    state: {
      flow: FLOW_MARKER,
      flow_id: flowId,
    },
  });
}

export async function completeLogin(callbackUrl: string): Promise<"/" | "/line/account-link"> {
  const user = await userManager.signinRedirectCallback(callbackUrl);
  const disposition = classifyCallbackState(
    user.state,
    readFlowId(window.sessionStorage),
  );
  if (disposition === "line-account-link") {
    return "/line/account-link";
  }
  if (disposition === "normal") {
    return "/";
  }

  clearFlowId(window.sessionStorage);
  await userManager.removeUser();
  throw new Error("OIDC callback state is invalid");
}

export async function localLogout(): Promise<void> {
  clearManualUploadSelection();
  clearPendingCustomerExport();
  clearPendingManualUploadDelete();
  authRenewalController.syncUser(null);
  await userManager.removeUser();
  window.location.assign("/");
}
