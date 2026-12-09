export const LINE_ACCOUNT_LINK_PATH = "/line/account-link";
export const LINE_ACCOUNT_LINK_RESULT_PATH = "/line/account-link/result";
export const CALLBACK_PATH = "/auth/callback";
export const FLOW_MARKER = "line-account-link-v1";
export const FLOW_STORAGE_KEY = "aibox.line-account-link.flow.v1";
export const FLOW_PROTOCOL_STORAGE_KEY = "aibox.line-account-link.protocol.v1";
export const FLOW_READBACK_STORAGE_KEY = "aibox.line-account-link.readback.v1";

const FLOW_ID_PATTERN = /^[A-Za-z0-9_-]{22}$/;
const KEY_VERSION_PATTERN = /^[A-Za-z0-9_-]{1,32}$/;
const B64URL_PATTERN = /^[A-Za-z0-9_-]+$/;
const HANDOFF_CHARACTER_PATTERN = /^[A-Za-z0-9._-]+$/;
const MAX_HANDOFF_LENGTH = 2_048;
const MAX_CALLBACK_LENGTH = 4_096;
const MAX_CALLBACK_FIELD_LENGTH = 2_048;
const V2_CANCEL_READBACK_PREFIX = "V2_CANCEL_READBACK:";
const V2_REDIRECT_READBACK_PREFIX = "V2_REDIRECT_READBACK:";

type LocationSnapshot = {
  readonly href: string;
  readonly origin: string;
  readonly pathname: string;
  readonly search: string;
  readonly hash: string;
};

type HistoryWriter = {
  replaceState(data: unknown, unused: string, url?: string | URL | null): void;
};

type StorageBoundary = Pick<Storage, "getItem" | "setItem" | "removeItem">;
type FlowProtocolVersion = "V1" | "V2" | "V3";

let pendingFlowProtocolVersion: FlowProtocolVersion | null = null;

export type PreReactEntry =
  | {
      kind: "line-account-link";
      handoff: string | null;
      invalidEntry: boolean;
    }
  | { kind: "callback"; callbackUrl: string | null }
  | { kind: "application" };

function decodeCanonicalBase64Url(
  value: string,
  minimumBytes: number,
  maximumBytes: number,
): boolean {
  if (!B64URL_PATTERN.test(value) || value.length % 4 === 1) {
    return false;
  }
  try {
    const padded = value.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - value.length % 4) % 4);
    const decoded = atob(padded);
    if (decoded.length < minimumBytes || decoded.length > maximumBytes) {
      return false;
    }
    const canonical = btoa(decoded)
      .replace(/=+$/u, "")
      .replace(/\+/g, "-")
      .replace(/\//g, "_");
    return canonical === value;
  } catch {
    return false;
  }
}

export function isFlowId(value: unknown): value is string {
  return typeof value === "string" && FLOW_ID_PATTERN.test(value);
}

export function isHandoffWireToken(value: unknown): value is string {
  if (
    typeof value !== "string"
    || value.length < 1
    || value.length > MAX_HANDOFF_LENGTH
    || !HANDOFF_CHARACTER_PATTERN.test(value)
  ) {
    return false;
  }
  const parts = value.split(".");
  if (parts.length !== 4) {
    return false;
  }
  const [prefix, version, nonce, ciphertext] = parts;
  const ciphertextMaximum = prefix === "lalh1"
    ? 1_296
    : prefix === "lalh2"
      ? 784
      : prefix === "lald3"
        ? 784
        : null;
  return ciphertextMaximum !== null
    && KEY_VERSION_PATTERN.test(version)
    && decodeCanonicalBase64Url(nonce, 12, 12)
    && decodeCanonicalBase64Url(ciphertext, 16, ciphertextMaximum);
}

function captureHandoff(rawHash: string): string | null {
  const prefix = "#handoff=";
  if (!rawHash.startsWith(prefix)) {
    return null;
  }
  const candidate = rawHash.slice(prefix.length);
  return isHandoffWireToken(candidate) ? candidate : null;
}

function isVisibleASCII(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code < 0x21 || code > 0x7e) {
      return false;
    }
  }
  return true;
}

function decodeCallbackField(value: string): string | null {
  if (
    value.length < 1
    || value.length > MAX_CALLBACK_FIELD_LENGTH
    || /%(?![0-9A-Fa-f]{2})/u.test(value)
  ) {
    return null;
  }
  try {
    const decoded = decodeURIComponent(value);
    return decoded.length > 0 ? decoded : null;
  } catch {
    return null;
  }
}

function validateCallbackHref(
  callbackHref: string,
  expectedOrigin: string,
  oidcAuthority: string,
): boolean {
  if (
    callbackHref.length < 1
    || callbackHref.length > MAX_CALLBACK_LENGTH
    || !isVisibleASCII(callbackHref)
  ) {
    return false;
  }

  let parsed: URL;
  try {
    parsed = new URL(callbackHref);
  } catch {
    return false;
  }
  if (
    parsed.origin !== expectedOrigin
    || parsed.pathname !== CALLBACK_PATH
    || parsed.username !== ""
    || parsed.password !== ""
    || parsed.hash !== ""
    || !parsed.search.startsWith("?")
    || parsed.search.length < 2
  ) {
    return false;
  }

  const fields = new Map<string, string>();
  for (const pair of parsed.search.slice(1).split("&")) {
    const equals = pair.indexOf("=");
    if (equals < 1) {
      return false;
    }
    const name = pair.slice(0, equals);
    const encodedValue = pair.slice(equals + 1);
    if (fields.has(name)) {
      return false;
    }
    const decodedValue = decodeCallbackField(encodedValue);
    if (decodedValue === null) {
      return false;
    }
    fields.set(name, decodedValue);
  }

  const successRequired = new Set(["code", "state"]);
  const successAllowed = new Set(["code", "state", "session_state", "iss"]);
  const errorRequired = new Set(["error", "state"]);
  const errorAllowed = new Set([
    "error",
    "state",
    "error_description",
    "error_uri",
    "session_state",
    "iss",
  ]);
  const success = [...successRequired].every((name) => fields.has(name))
    && [...fields.keys()].every((name) => successAllowed.has(name));
  const error = [...errorRequired].every((name) => fields.has(name))
    && [...fields.keys()].every((name) => errorAllowed.has(name));
  if (success === error) {
    return false;
  }
  return !fields.has("iss") || fields.get("iss") === oidcAuthority;
}

export function coordinatePreReactEntry({
  location,
  history,
  oidcAuthority,
  expectedOrigin = location.origin,
}: {
  location: LocationSnapshot;
  history: HistoryWriter;
  oidcAuthority: string;
  expectedOrigin?: string;
}): PreReactEntry {
  pendingFlowProtocolVersion = null;
  if (location.pathname === CALLBACK_PATH) {
    const callbackHref = location.href;
    history.replaceState(null, "", CALLBACK_PATH);
    return {
      kind: "callback",
      callbackUrl: location.origin === expectedOrigin
        && validateCallbackHref(callbackHref, expectedOrigin, oidcAuthority)
        ? callbackHref
        : null,
    };
  }

  if (location.pathname === LINE_ACCOUNT_LINK_PATH) {
    const rawHash = location.hash;
    const hasInput = rawHash !== "" || location.search !== "";
    if (hasInput) {
      history.replaceState(null, "", LINE_ACCOUNT_LINK_PATH);
    }
    const handoff = location.search === "" ? captureHandoff(rawHash) : null;
    if (handoff !== null) {
      pendingFlowProtocolVersion = handoff.startsWith("lald3.") ? "V3" : handoff.startsWith("lalh2.") ? "V2" : "V1";
    }
    return {
      kind: "line-account-link",
      handoff,
      invalidEntry: hasInput && handoff === null,
    };
  }

  return { kind: "application" };
}

export type CallbackStateDisposition = "normal" | "line-account-link" | "invalid";

export function classifyCallbackState(
  state: unknown,
  storedFlowId: string | null,
): CallbackStateDisposition {
  if (state === undefined) {
    return "normal";
  }
  if (typeof state !== "object" || state === null || Array.isArray(state)) {
    return "invalid";
  }
  const record = state as Record<string, unknown>;
  const keys = Object.keys(record).sort();
  if (
    keys.length !== 2
    || keys[0] !== "flow"
    || keys[1] !== "flow_id"
    || record.flow !== FLOW_MARKER
    || !isFlowId(record.flow_id)
    || record.flow_id !== storedFlowId
  ) {
    return "invalid";
  }
  return "line-account-link";
}

export function readFlowId(storage: StorageBoundary): string | null {
  try {
    const value = storage.getItem(FLOW_STORAGE_KEY);
    if (value === null || isFlowId(value)) {
      return value;
    }
    storage.removeItem(FLOW_STORAGE_KEY);
  } catch {
    // Per-tab storage is required for this flow; inaccessible storage fails closed.
  }
  return null;
}

export function storeFlowId(storage: StorageBoundary, flowId: string): void {
  if (!isFlowId(flowId)) {
    throw new Error("Invalid LINE account-link flow");
  }
  storage.setItem(FLOW_STORAGE_KEY, flowId);
  storage.removeItem(FLOW_READBACK_STORAGE_KEY);
  if (pendingFlowProtocolVersion === "V2" || pendingFlowProtocolVersion === "V3") {
    storage.setItem(FLOW_PROTOCOL_STORAGE_KEY, pendingFlowProtocolVersion);
  } else {
    storage.removeItem(FLOW_PROTOCOL_STORAGE_KEY);
  }
  pendingFlowProtocolVersion = null;
}

export function readFlowProtocolVersion(storage: StorageBoundary): FlowProtocolVersion {
  try {
    const value = storage.getItem(FLOW_PROTOCOL_STORAGE_KEY);
    if (value === "V2" || value === "V3") {
      return value;
    }
    if (value !== null) {
      storage.removeItem(FLOW_PROTOCOL_STORAGE_KEY);
    }
  } catch {
    // An inaccessible or malformed marker cannot opt a flow into V2 behavior.
  }
  return "V1";
}

export function markV2CancellationReadback(
  storage: StorageBoundary,
  flowId: string,
): void {
  if (
    !isFlowId(flowId)
    || readFlowId(storage) !== flowId
    || readFlowProtocolVersion(storage) !== "V2"
  ) {
    throw new Error("Invalid LINE account-link cancellation readback flow");
  }
  storage.setItem(FLOW_READBACK_STORAGE_KEY, `${V2_CANCEL_READBACK_PREFIX}${flowId}`);
}

export function hasV2CancellationReadback(
  storage: StorageBoundary,
  flowId: string,
): boolean {
  return readV2ReadbackMode(storage, flowId) === "cancel";
}

export type V2ReadbackMode = "cancel" | "redirect" | "invalid" | null;

export function readV2ReadbackMode(
  storage: StorageBoundary,
  flowId: string,
): V2ReadbackMode {
  if (!isFlowId(flowId)) {
    return "invalid";
  }
  try {
    const marker = storage.getItem(FLOW_READBACK_STORAGE_KEY);
    if (marker === null) {
      return null;
    }
    if (
      readFlowId(storage) !== flowId
      || readFlowProtocolVersion(storage) !== "V2"
    ) {
      return "invalid";
    }
    if (marker === `${V2_CANCEL_READBACK_PREFIX}${flowId}`) {
      return "cancel";
    }
    if (marker === `${V2_REDIRECT_READBACK_PREFIX}${flowId}`) {
      return "redirect";
    }
    return "invalid";
  } catch {
    return "invalid";
  }
}

export function markV2RedirectReadback(
  storage: StorageBoundary,
  flowId: string,
): void {
  if (
    !isFlowId(flowId)
    || readFlowId(storage) !== flowId
    || readFlowProtocolVersion(storage) !== "V2"
  ) {
    throw new Error("Invalid LINE account-link redirect readback flow");
  }
  storage.setItem(FLOW_READBACK_STORAGE_KEY, `${V2_REDIRECT_READBACK_PREFIX}${flowId}`);
  if (readV2ReadbackMode(storage, flowId) !== "redirect") {
    throw new Error("LINE account-link redirect readback could not be verified");
  }
}

export function clearV2CancellationReadback(
  storage: StorageBoundary,
  flowId: string,
): void {
  if (!isFlowId(flowId)) {
    return;
  }
  try {
    const marker = storage.getItem(FLOW_READBACK_STORAGE_KEY);
    if (marker === `${V2_CANCEL_READBACK_PREFIX}${flowId}`) {
      storage.removeItem(FLOW_READBACK_STORAGE_KEY);
    }
  } catch {
    // Terminal display is already fail closed; do not surface storage internals.
  }
}

export function clearV2Readback(
  storage: StorageBoundary,
  flowId: string,
): void {
  if (!isFlowId(flowId)) {
    return;
  }
  try {
    const marker = storage.getItem(FLOW_READBACK_STORAGE_KEY);
    if (
      marker === `${V2_CANCEL_READBACK_PREFIX}${flowId}`
      || marker === `${V2_REDIRECT_READBACK_PREFIX}${flowId}`
    ) {
      storage.removeItem(FLOW_READBACK_STORAGE_KEY);
    }
  } catch {
    // Terminal display is already fail closed; do not surface storage internals.
  }
}

export function clearFlowId(storage: StorageBoundary): void {
  try {
    storage.removeItem(FLOW_STORAGE_KEY);
    storage.removeItem(FLOW_PROTOCOL_STORAGE_KEY);
    storage.removeItem(FLOW_READBACK_STORAGE_KEY);
  } catch {
    // The caller is already failing closed; do not expose storage details.
  }
  pendingFlowProtocolVersion = null;
}
