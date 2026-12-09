import {
  ArrowRightOutlined,
  CheckCircleOutlined,
  CloseOutlined,
  LinkOutlined,
  LockOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import { Alert, Button, Spin, Tag, Typography } from "antd";
import type { User } from "oidc-client-ts";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  APIError,
  apiGet,
  cancelLineAccountLink,
  confirmLineAccountLink,
  confirmRedirectDisposition,
  inspectLineAccountLink,
} from "./api";
import type {
  CurrentUserResponse,
  LineAccountLinkInspectionResponse,
  LineAccountLinkV2Status,
} from "./api";
import { beginLineAccountLinkLogin, userManager } from "./auth";
import {
  clearFlowId,
  clearV2Readback,
  markV2CancellationReadback,
  markV2RedirectReadback,
  readFlowId,
  readFlowProtocolVersion,
  readV2ReadbackMode,
} from "./lineAccountLinkEntry";
import type { V2ReadbackMode } from "./lineAccountLinkEntry";

const { Title, Paragraph, Text } = Typography;
const REDIRECT_PATH = "/api/v1/integrations/line/account-links/redirect";

type ViewState =
  | "loading"
  | "login"
  | "ready"
  | "issuing"
  | "waiting-line"
  | "completed"
  | "cancelled"
  | "expired"
  | "provider-rejected"
  | "unknown"
  | "unavailable"
  | "restart"
  | "cancel-reconciling"
  | "deadline-reconciling"
  | "redirecting";

type InspectReason = "normal" | "cancel" | "deadline";

type LineAccountLinkPageProps = {
  initialError: string | null;
  forceRestart: boolean;
};

function submitRedirectForm(flowId: string, submitted: { current: boolean }): boolean {
  if (submitted.current) {
    return false;
  }
  submitted.current = true;

  const form = document.createElement("form");
  form.method = "post";
  form.action = REDIRECT_PATH;
  form.enctype = "application/x-www-form-urlencoded";

  const intent = document.createElement("input");
  intent.type = "hidden";
  intent.name = "intent";
  intent.value = "redirect";
  form.append(intent);

  const flow = document.createElement("input");
  flow.type = "hidden";
  flow.name = "flow_id";
  flow.value = flowId;
  form.append(flow);

  document.body.append(form);
  try {
    form.submit();
  } finally {
    form.remove();
  }
  return true;
}

function restartCopy(initialError: string | null): string {
  return initialError ?? "這次連結已結束或逾時。為了保護帳號，請回到 LINE 重新點選帳號連結。";
}

function expiryPresentation(expiresAt: string, nowMs: number): {
  absolute: string;
  remaining: string;
} | null {
  const expiryMs = Date.parse(expiresAt);
  if (!Number.isFinite(expiryMs)) {
    return null;
  }
  const parts = new Intl.DateTimeFormat("zh-TW", {
    timeZone: "Asia/Taipei",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(expiryMs));
  const part = (type: Intl.DateTimeFormatPartTypes): string => (
    parts.find((candidate) => candidate.type === type)?.value ?? ""
  );
  const remainingSeconds = Math.max(0, Math.ceil((expiryMs - nowMs) / 1_000));
  const minutes = Math.floor(remainingSeconds / 60).toString().padStart(2, "0");
  const seconds = (remainingSeconds % 60).toString().padStart(2, "0");
  return {
    absolute: `台灣時間 ${part("hour")}:${part("minute")}:${part("second")} 到期`,
    remaining: remainingSeconds > 0 ? `約剩 ${minutes}:${seconds}` : "可能已到期，請重新核對",
  };
}

function v2ExpiryPresentation(expiresAt: string, nowMs: number): {
  absolute: string;
  remaining: string;
} | null {
  const expiryMs = Date.parse(expiresAt);
  if (!Number.isFinite(expiryMs)) {
    return null;
  }
  const parts = new Intl.DateTimeFormat("zh-TW", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(expiryMs));
  const part = (type: Intl.DateTimeFormatPartTypes): string => (
    parts.find((candidate) => candidate.type === type)?.value ?? ""
  );
  const remainingSeconds = Math.max(0, Math.ceil((expiryMs - nowMs) / 1_000));
  const hours = Math.floor(remainingSeconds / 3_600).toString().padStart(2, "0");
  const minutes = Math.floor((remainingSeconds % 3_600) / 60).toString().padStart(2, "0");
  const seconds = (remainingSeconds % 60).toString().padStart(2, "0");
  return {
    absolute: (
      `台灣時間 ${part("year")}/${part("month")}/${part("day")} `
      + `${part("hour")}:${part("minute")}:${part("second")} (UTC+08:00) 到期`
    ),
    remaining: remainingSeconds > 0
      ? `約剩 ${hours}:${minutes}:${seconds}`
      : "期限已到，正在重新核對伺服器狀態",
  };
}

function v2View(status: LineAccountLinkV2Status): ViewState {
  switch (status) {
    case "READY": return "ready";
    case "ISSUING": return "issuing";
    case "WAITING_LINE": return "waiting-line";
    case "COMPLETED": return "completed";
    case "CANCELLED": return "cancelled";
    case "EXPIRED": return "expired";
    case "PROVIDER_REJECTED": return "provider-rejected";
    case "UNKNOWN": return "unknown";
    default: return "unavailable";
  }
}

function readLegacyProtocolVersion(storage: Storage): "V1" | "V2" {
  return readFlowProtocolVersion(storage) === "V2" ? "V2" : "V1";
}

export default function LineAccountLinkPage(props: LineAccountLinkPageProps) {
  const [direct] = useState(() => readFlowId(window.sessionStorage) !== null
    && readFlowProtocolVersion(window.sessionStorage) === "V3");
  return direct ? <DirectLineAccountLinkPage {...props} /> : <LegacyLineAccountLinkPage {...props} />;
}

function DirectLineAccountLinkPage({ initialError, forceRestart }: LineAccountLinkPageProps) {
  const [view, setView] = useState<"loading" | "login" | "completed" | "unavailable" | "restart">("loading");
  const [message, setMessage] = useState<string | null>(initialError);
  const [accountName, setAccountName] = useState<string | null>(null);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const completed = useRef(false);
  const [flowId] = useState(() => readFlowId(window.sessionStorage));

  const finish = useCallback(async () => {
    if (inFlight.current || completed.current) return;
    if (forceRestart || initialError || flowId === null
      || readFlowId(window.sessionStorage) !== flowId
      || readFlowProtocolVersion(window.sessionStorage) !== "V3") {
      clearFlowId(window.sessionStorage);
      setView("restart");
      return;
    }
    inFlight.current = true;
    const current = () => mounted.current && readFlowId(window.sessionStorage) === flowId;
    setView("loading");
    setMessage(null);
    try {
      const user = await userManager.getUser();
      if (!current()) return;
      if (!user || user.expired) {
        if (user) await userManager.removeUser();
        if (current()) setView("login");
        return;
      }
      const receipt = await confirmLineAccountLink(flowId, user.access_token, "V3");
      if (!current()) return;
      if (!receipt) throw new Error("Missing completion receipt");
      completed.current = true;
      setAccountName(receipt.account_display_name);
      clearFlowId(window.sessionStorage);
      setView("completed");
    } catch (error) {
      if (!current()) return;
      if (error instanceof APIError && error.status === 401) {
        try {
          await userManager.removeUser();
          if (current()) setView("login");
        } catch {
          setMessage("無法清除已失效的登入狀態，請稍後重試。");
          setView("unavailable");
        }
      } else if (error instanceof APIError && error.status === 502) {
        clearFlowId(window.sessionStorage);
        setMessage("伺服器完成結果無法驗證，請回到 LINE 重新開始。");
        setView("restart");
      } else if (error instanceof APIError && (error.status === 400 || error.status === 404)) {
        clearFlowId(window.sessionStorage);
        setMessage("此次連結已失效，請回到 LINE 重新傳送「連結帳號」。");
        setView("restart");
      } else {
        setMessage("暫時無法確認連結結果；原流程仍保留，可重試核對，不會重複建立連結。");
        setView("unavailable");
      }
    } finally {
      inFlight.current = false;
    }
  }, [flowId, forceRestart, initialError]);

  useEffect(() => {
    mounted.current = true;
    void finish();
    return () => { mounted.current = false; };
  }, [finish]);

  const login = async () => {
    if (flowId === null || inFlight.current) return;
    inFlight.current = true;
    setMessage(null);
    try {
      await beginLineAccountLinkLogin(flowId);
    } catch {
      if (mounted.current) setMessage("無法啟動 AI Box 登入，請稍後重試。");
    } finally {
      inFlight.current = false;
    }
  };

  return (
    <main className="line-link-page">
      <section className="link-card" aria-labelledby="line-link-title">
        <div className="link-state">
          <Title id="line-link-title" level={2}>
            {view === "completed" ? "LINE 帳號連結完成"
              : view === "restart" ? "請從 LINE 重新開始" : "連結 LINE 與 AI Box 帳號"}
          </Title>
          {view === "loading" && <><Spin /><Paragraph>正在完成 LINE 帳號連結</Paragraph></>}
          {view === "login" && <>
            <Paragraph>只需登入 AI Box 公司帳號，登入後會自動完成連結。</Paragraph>
            <Button type="primary" onClick={() => void login()}>使用公司帳號繼續</Button>
          </>}
          {view === "completed" && <>
            <CheckCircleOutlined />
            <Paragraph>LINE 帳號已與 AI Box 帳號「{accountName}」完成連結</Paragraph>
            <Paragraph>請回到 LINE 繼續提問；資料權限仍依 AI Box 帳號與文件 ACL 判定。</Paragraph>
          </>}
          {message && <Alert type="warning" message={message} showIcon />}
          {view === "unavailable" && <Button onClick={() => void finish()}>重試完成連結</Button>}
          {view === "restart" && <Paragraph>請回到 LINE 重新傳送「連結帳號」。</Paragraph>}
        </div>
      </section>
    </main>
  );
}

function LegacyLineAccountLinkPage({
  initialError,
  forceRestart,
}: LineAccountLinkPageProps) {
  const [view, setView] = useState<ViewState>("loading");
  const [flowId, setFlowId] = useState<string | null>(null);
  const [expiresAt, setExpiresAt] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [protocolVersion, setProtocolVersion] = useState<"V1" | "V2" | null>(() => (
    readFlowId(window.sessionStorage) === null
      ? null
      : readLegacyProtocolVersion(window.sessionStorage)
  ));
  const [message, setMessage] = useState<string | null>(initialError);
  const [accountName, setAccountName] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [contextRecovery, setContextRecovery] = useState(false);
  const [initialReadback] = useState<{
    flowId: string | null;
    mode: V2ReadbackMode;
  }>(() => {
    const storedFlow = readFlowId(window.sessionStorage);
    return {
      flowId: storedFlow,
      mode: storedFlow === null
        ? null
        : readV2ReadbackMode(window.sessionStorage, storedFlow),
    };
  });
  const confirmStarted = useRef(false);
  const redirectSubmitted = useRef(false);
  const mounted = useRef(false);
  const inspectEpoch = useRef(0);
  const readbackFlow = useRef<string | null>(
    initialReadback.mode === null ? null : initialReadback.flowId,
  );
  const readbackMode = useRef<V2ReadbackMode>(initialReadback.mode);
  const reconciledDeadline = useRef<string | null>(null);
  const protocolVersionRef = useRef<"V1" | "V2" | null>(protocolVersion);
  const expiresAtRef = useRef<string | null>(expiresAt);
  const serverClockAnchor = useRef<{
    serverTimeMs: number;
    monotonicMs: number;
    epoch: number;
    flowId: string;
  } | null>(null);

  protocolVersionRef.current = protocolVersion;
  expiresAtRef.current = expiresAt;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      inspectEpoch.current += 1;
    };
  }, []);

  const invalidateInspections = useCallback(() => {
    inspectEpoch.current += 1;
  }, []);

  const estimatedV2ServerNow = useCallback((): number | null => {
    const anchor = serverClockAnchor.current;
    if (anchor === null) {
      return null;
    }
    return anchor.serverTimeMs + Math.max(0, performance.now() - anchor.monotonicMs);
  }, []);

  const submitV2Redirect = useCallback((activeFlowId: string): boolean => {
    try {
      markV2RedirectReadback(window.sessionStorage, activeFlowId);
      if (readV2ReadbackMode(window.sessionStorage, activeFlowId) !== "redirect") {
        throw new Error("redirect readback verification failed");
      }
    } catch {
      readbackFlow.current = activeFlowId;
      readbackMode.current = "invalid";
      setMessage("瀏覽器目前無法保存返回 LINE 後的安全核對狀態，因此尚未送出。請稍後再試。");
      setView("unavailable");
      return false;
    }
    readbackFlow.current = activeFlowId;
    readbackMode.current = "redirect";
    setView("redirecting");
    return submitRedirectForm(activeFlowId, redirectSubmitted);
  }, []);

  const moveToReauthentication = useCallback(async (
    canApply: () => boolean,
  ): Promise<void> => {
    let removalFailed = false;
    try {
      await userManager.removeUser();
    } catch {
      removalFailed = true;
    }
    if (!canApply()) {
      return;
    }
    setBusy(false);
    setAccountName(null);
    setMessage(removalFailed
      ? "登入狀態已失效，但系統無法自動清除已失效的登入狀態；請重新登入。"
      : "登入狀態已失效，請重新登入後繼續核對。"
    );
    setView("login");
  }, []);

  const inspect = useCallback(async (
    reason: InspectReason = "normal",
  ): Promise<LineAccountLinkInspectionResponse | null> => {
    const epoch = inspectEpoch.current + 1;
    inspectEpoch.current = epoch;
    const activeFlowId = readFlowId(window.sessionStorage);
    const storedReadbackMode = activeFlowId === null
      ? null
      : readV2ReadbackMode(window.sessionStorage, activeFlowId);
    if (forceRestart && storedReadbackMode === null) {
      clearFlowId(window.sessionStorage);
      if (mounted.current && epoch === inspectEpoch.current) {
        setFlowId(null);
        setView("restart");
      }
      return null;
    }
    if (initialError !== null) {
      clearFlowId(window.sessionStorage);
      if (mounted.current && epoch === inspectEpoch.current) {
        setFlowId(null);
        setMessage(initialError);
        setView("restart");
      }
      return null;
    }

    if (activeFlowId === null) {
      if (mounted.current && epoch === inspectEpoch.current) {
        setView("restart");
      }
      return null;
    }
    const storedProtocol = readLegacyProtocolVersion(window.sessionStorage);
    if (storedReadbackMode !== null) {
      readbackFlow.current = activeFlowId;
      readbackMode.current = storedReadbackMode;
    }
    const canApply = (): boolean => (
      mounted.current
      && epoch === inspectEpoch.current
      && readFlowId(window.sessionStorage) === activeFlowId
    );
    const showProtocolMismatch = (): void => {
      expiresAtRef.current = null;
      setExpiresAt(null);
      setMessage(
        "伺服器回傳的協定版本與這個流程不一致；本頁只會繼續安全讀取，不會確認、取消或返回 LINE。",
      );
      setView("unknown");
    };
    protocolVersionRef.current = storedProtocol;
    setProtocolVersion(storedProtocol);
    setFlowId(activeFlowId);
    setAccountName(null);
    if (reason === "cancel" || readbackMode.current === "cancel") {
      setMessage("取消已送出，正在讀取最終狀態；不會重複送出取消或確認。");
      setView("cancel-reconciling");
    } else if (readbackMode.current === "redirect") {
      setMessage("已送出返回 LINE，正在讀取最終狀態；不會重複送出。");
      setView("redirecting");
    } else if (readbackMode.current === "invalid") {
      setMessage("瀏覽器中的安全核對狀態無法驗證；本頁只會讀取結果，不會送出任何操作。");
      setView("unknown");
    } else if (reason === "deadline") {
      setMessage(null);
      setView("deadline-reconciling");
    } else {
      setMessage(null);
      setView("loading");
    }

    let user: User | null;
    try {
      user = await userManager.getUser();
    } catch {
      if (canApply()) {
        setMessage("暫時無法讀取登入狀態，請稍後重試。");
        setView("unavailable");
      }
      return null;
    }
    if (!canApply()) {
      return null;
    }
    if (!user || user.expired) {
      if (user?.expired) {
        await moveToReauthentication(canApply);
        return null;
      }
      if (reason === "cancel" || readbackMode.current === "cancel") {
        setMessage("取消已送出；請登入後核對最終狀態。系統不會重複送出取消或確認。");
      }
      setView("login");
      return null;
    }

    try {
      const result = await inspectLineAccountLink(activeFlowId, user.access_token);
      if (!canApply()) {
        return null;
      }
      if (readFlowProtocolVersion(window.sessionStorage) !== storedProtocol) {
        showProtocolMismatch();
        return null;
      }
      const responseProtocol = "version" in result ? "V2" : "V1";
      if (responseProtocol !== storedProtocol) {
        showProtocolMismatch();
        return null;
      }
      if (result.status === "READY") {
        const account = await apiGet<CurrentUserResponse>("/api/v1/me", user.access_token);
        if (!canApply()) {
          return null;
        }
        const displayName = typeof account.display_name === "string"
          ? account.display_name.trim()
          : "";
        if (account.membership_status !== "ACTIVE" || displayName.length === 0) {
          setMessage("目前無法核對要連結的 AI Box 帳號，請重新登入後再試。");
          setView("unavailable");
          return null;
        }
        setAccountName(displayName);
      }
      if ("version" in result) {
        const observedAt = performance.now();
        const trustedServerTime = Date.parse(result.server_time);
        const trustedExpiry = result.expires_at === null ? null : Date.parse(result.expires_at);
        protocolVersionRef.current = "V2";
        expiresAtRef.current = result.expires_at;
        if (!Number.isFinite(trustedServerTime)) {
          showProtocolMismatch();
          return null;
        }
        serverClockAnchor.current = {
          serverTimeMs: trustedServerTime,
          monotonicMs: observedAt,
          epoch,
          flowId: activeFlowId,
        };
        setProtocolVersion("V2");
        setContextRecovery(false);
        setNowMs(trustedServerTime);
        setExpiresAt(result.expires_at);
        const activeReadback = readbackFlow.current === activeFlowId
          ? readbackMode.current
          : null;
        if (
          result.status === "READY"
          && trustedExpiry !== null
          && trustedExpiry <= trustedServerTime
        ) {
          setMessage("確認期限已到，伺服器仍回傳舊狀態；目前不會送出任何操作。");
          setView("unavailable");
        } else if (activeReadback !== null && result.status === "READY") {
          setMessage(activeReadback === "cancel"
            ? "取消結果仍待確認；本頁只會讀取狀態，不會恢復確認或取消操作。"
            : "返回 LINE 的結果仍待確認；本頁只會讀取狀態，不會重複送出。"
          );
          setView("unknown");
        } else if (result.can_redirect && activeReadback === null) {
          submitV2Redirect(activeFlowId);
        } else {
          if ([
            "CANCELLED",
            "COMPLETED",
            "EXPIRED",
            "PROVIDER_REJECTED",
          ].includes(result.status)) {
            readbackFlow.current = null;
            readbackMode.current = null;
            clearV2Readback(window.sessionStorage, activeFlowId);
          }
          setMessage(null);
          setView(v2View(result.status));
        }
        return result;
      }
      protocolVersionRef.current = "V1";
      expiresAtRef.current = result.expires_at;
      serverClockAnchor.current = null;
      setProtocolVersion("V1");
      setNowMs(Date.now());
      setExpiresAt(result.expires_at);
      setView("ready");
      return result;
    } catch (error) {
      if (!canApply()) {
        return null;
      }
      if (readFlowProtocolVersion(window.sessionStorage) !== storedProtocol) {
        showProtocolMismatch();
        return null;
      }
      if (error instanceof APIError && error.status === 401) {
        await moveToReauthentication(canApply);
        return null;
      }
      if (error instanceof APIError && (error.status === 400 || error.status === 404)) {
        if (storedProtocol === "V1") {
          clearFlowId(window.sessionStorage);
          setFlowId(null);
          setMessage("這次安全連結已無法使用，請回到 LINE 重新開始。");
          setView("restart");
          return null;
        }
        if (readbackFlow.current === activeFlowId && readbackMode.current !== null) {
          setMessage(readbackMode.current === "cancel"
            ? "取消結果目前仍無法驗證；安全查詢能力會保留，本頁不會恢復操作或再次送出取消。"
            : "返回 LINE 的結果目前仍無法驗證；安全查詢能力會保留，本頁不會重複送出。"
          );
          setView("unknown");
          return null;
        }
        setContextRecovery(true);
        expiresAtRef.current = null;
        serverClockAnchor.current = null;
        setExpiresAt(null);
        setMessage("目前登入帳號或連結狀態無法核對。請以先前核對的公司帳號登入後查看。");
        setView("unavailable");
        return null;
      }
      setMessage(error instanceof APIError ? error.message : "暫時無法確認連結狀態，請稍後重試。");
      setView("unavailable");
      return null;
    }
  }, [forceRestart, initialError, moveToReauthentication, submitV2Redirect]);

  useEffect(() => {
    void inspect();
  }, [inspect]);

  useEffect(() => {
    const recheckForChangedIdentity = () => {
      const activeFlowId = readFlowId(window.sessionStorage);
      if (!mounted.current || activeFlowId === null) {
        return;
      }
      invalidateInspections();
      confirmStarted.current = false;
      setBusy(false);
      void inspect();
    };
    const showLoginForRemovedIdentity = () => {
      const activeFlowId = readFlowId(window.sessionStorage);
      invalidateInspections();
      confirmStarted.current = false;
      setBusy(false);
      if (!mounted.current || activeFlowId === null) {
        return;
      }
      setFlowId(activeFlowId);
      setMessage("登入帳號已變更；請使用公司帳號登入後重新核對同一次連結。");
      setView("login");
    };
    const removeUserLoaded = userManager.events.addUserLoaded(recheckForChangedIdentity);
    const removeUserUnloaded = userManager.events.addUserUnloaded(showLoginForRemovedIdentity);
    return () => {
      removeUserLoaded();
      removeUserUnloaded();
    };
  }, [inspect, invalidateInspections]);

  useEffect(() => {
    if (expiresAt === null) {
      return undefined;
    }
    const updateNow = () => {
      const estimated = protocolVersion === "V2" ? estimatedV2ServerNow() : Date.now();
      if (estimated !== null) {
        setNowMs(estimated);
      }
    };
    updateNow();
    const interval = window.setInterval(
      updateNow,
      1_000,
    );
    return () => window.clearInterval(interval);
  }, [estimatedV2ServerNow, expiresAt, protocolVersion]);

  const reconcileExpiredDeadline = useCallback((
    activeFlowId: string,
    deadline: string,
  ): void => {
    const key = `${activeFlowId}:${deadline}`;
    if (reconciledDeadline.current === key) {
      return;
    }
    reconciledDeadline.current = key;
    const estimated = estimatedV2ServerNow();
    if (estimated !== null) {
      setNowMs(estimated);
    }
    setMessage(null);
    setView("deadline-reconciling");
    void inspect("deadline");
  }, [estimatedV2ServerNow, inspect]);

  useEffect(() => {
    if (
      protocolVersion !== "V2"
      || view !== "ready"
      || flowId === null
      || expiresAt === null
    ) {
      return undefined;
    }
    const deadlineMs = Date.parse(expiresAt);
    if (!Number.isFinite(deadlineMs)) {
      return undefined;
    }
    const estimated = estimatedV2ServerNow();
    if (estimated === null) {
      return undefined;
    }
    const remainingMs = Math.max(0, deadlineMs - estimated);
    const timeout = window.setTimeout(
      () => reconcileExpiredDeadline(flowId, expiresAt),
      remainingMs,
    );
    return () => window.clearTimeout(timeout);
  }, [estimatedV2ServerNow, expiresAt, flowId, protocolVersion, reconcileExpiredDeadline, view]);

  useEffect(() => {
    const reInspectOnForeground = () => {
      if (document.visibilityState === "visible") {
        void inspect();
      }
    };
    document.addEventListener("visibilitychange", reInspectOnForeground);
    return () => document.removeEventListener("visibilitychange", reInspectOnForeground);
  }, [inspect]);

  const expiry = expiresAt === null
    ? null
    : protocolVersion === "V2"
      ? v2ExpiryPresentation(expiresAt, nowMs)
      : expiryPresentation(expiresAt, nowMs);
  const v2DeadlineElapsed = protocolVersion === "V2"
    && expiresAt !== null
    && nowMs >= Date.parse(expiresAt);
  const anyReadbackActive = flowId !== null
    && readbackFlow.current === flowId
    && readbackMode.current !== null;

  const login = useCallback(async (replaceIdentity = false) => {
    if (flowId === null || busy) {
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await beginLineAccountLinkLogin(flowId, {
        forceReauthentication: replaceIdentity,
      });
    } catch {
      setMessage(replaceIdentity
        ? "無法切換公司帳號；原連結仍保留，請稍後重試或重新核對目前狀態。"
        : "無法啟動公司帳號登入，請稍後重試。"
      );
      setBusy(false);
    }
  }, [busy, flowId]);

  const cancel = useCallback(async () => {
    if (flowId === null || busy) {
      return;
    }
    const effectiveProtocol = protocolVersionRef.current
      ?? readFlowProtocolVersion(window.sessionStorage);
    const storedReadbackMode = effectiveProtocol === "V2"
      ? readV2ReadbackMode(window.sessionStorage, flowId)
      : null;
    const effectiveReadbackMode = readbackFlow.current === flowId
      ? readbackMode.current
      : storedReadbackMode;
    if (effectiveProtocol === "V2" && effectiveReadbackMode !== null) {
      readbackFlow.current = flowId;
      readbackMode.current = effectiveReadbackMode;
      invalidateInspections();
      setBusy(false);
      setMessage(effectiveReadbackMode === "cancel"
        ? "取消結果正在安全核對；本頁不會再次送出取消或確認。"
        : "返回 LINE 的結果正在安全核對；本頁不會送出取消、確認或第二次返回。"
      );
      setView("unknown");
      return;
    }
    const currentDeadline = expiresAtRef.current;
    if (
      effectiveProtocol === "V2"
      && currentDeadline !== null
      && (estimatedV2ServerNow() ?? Number.POSITIVE_INFINITY) >= Date.parse(currentDeadline)
    ) {
      reconcileExpiredDeadline(flowId, currentDeadline);
      return;
    }
    setBusy(true);
    setMessage(null);
    if (effectiveProtocol === "V2") {
      try {
        markV2CancellationReadback(window.sessionStorage, flowId);
      } catch {
        setBusy(false);
        setMessage("瀏覽器目前無法保存取消後的安全核對狀態，因此尚未送出取消。請稍後再試。");
        setView("unavailable");
        return;
      }
      readbackFlow.current = flowId;
      readbackMode.current = "cancel";
      invalidateInspections();
      setMessage("取消已送出，正在讀取最終狀態；不會重複送出取消或確認。");
      setView("cancel-reconciling");
      try {
        await cancelLineAccountLink(flowId);
      } catch {
        // Once DELETE crosses the network boundary, only a readback can resolve its outcome.
      }
      await inspect("cancel");
      if (mounted.current) {
        setBusy(false);
      }
      return;
    }
    try {
      await cancelLineAccountLink(flowId);
      invalidateInspections();
      clearFlowId(window.sessionStorage);
      setFlowId(null);
      setView("restart");
    } catch (error) {
      setMessage(error instanceof APIError ? error.message : "暫時無法取消，請稍後重試。");
    } finally {
      setBusy(false);
    }
  }, [
    busy,
    flowId,
    inspect,
    invalidateInspections,
    reconcileExpiredDeadline,
    estimatedV2ServerNow,
  ]);

  const confirm = useCallback(async () => {
    if (
      flowId === null
      || busy
      || confirmStarted.current
      || redirectSubmitted.current
      || anyReadbackActive
    ) {
      return;
    }
    const currentDeadline = expiresAtRef.current;
    if (
      protocolVersionRef.current === "V2"
      && currentDeadline !== null
      && (estimatedV2ServerNow() ?? Number.POSITIVE_INFINITY) >= Date.parse(currentDeadline)
    ) {
      reconcileExpiredDeadline(flowId, currentDeadline);
      return;
    }
    confirmStarted.current = true;
    let user: User | null;
    try {
      user = await userManager.getUser();
    } catch {
      confirmStarted.current = false;
      setMessage("暫時無法讀取登入狀態，請重新登入後再試。");
      setView("unavailable");
      return;
    }
    if (!user || user.expired) {
      confirmStarted.current = false;
      setView("login");
      return;
    }

    setBusy(true);
    setMessage(null);
    try {
      await confirmLineAccountLink(flowId, user.access_token);
      const disposition = confirmRedirectDisposition(
        { kind: "response", status: 204 },
        protocolVersion ?? "V1",
      );
      if (disposition === "inspect") {
        await inspect();
      } else if (disposition === "submit") {
        if (protocolVersion === "V2") {
          submitV2Redirect(flowId);
        } else {
          setView("redirecting");
          submitRedirectForm(flowId, redirectSubmitted);
        }
      }
    } catch (error) {
      if (protocolVersion === "V2") {
        if (error instanceof APIError && error.status === 401) {
          await moveToReauthentication(() => (
            mounted.current && readFlowId(window.sessionStorage) === flowId
          ));
        } else if (
          error instanceof APIError
          && (error.status === 400 || error.status === 404)
        ) {
          setContextRecovery(true);
          expiresAtRef.current = null;
          serverClockAnchor.current = null;
          setExpiresAt(null);
          setMessage("目前登入帳號或連結狀態無法核對。請以先前核對的公司帳號登入後查看。");
          setView("unavailable");
        } else {
          await inspect();
        }
        return;
      }
      if (error instanceof APIError) {
        if (confirmRedirectDisposition({ kind: "response", status: error.status }) === "submit") {
          setView("redirecting");
          submitRedirectForm(flowId, redirectSubmitted);
          return;
        }
        if (error.status === 401) {
          await moveToReauthentication(() => (
            mounted.current && readFlowId(window.sessionStorage) === flowId
          ));
        } else if (error.status === 400 || error.status === 404) {
          clearFlowId(window.sessionStorage);
          setFlowId(null);
          setMessage("這次安全連結已無法使用，請回到 LINE 重新開始。");
          setView("restart");
        } else {
          setMessage(error.message);
          setView("unavailable");
        }
      } else if (confirmRedirectDisposition({ kind: "network-error" }) === "submit") {
        setView("redirecting");
        submitRedirectForm(flowId, redirectSubmitted);
      }
    } finally {
      if (!redirectSubmitted.current) {
        confirmStarted.current = false;
      }
      setBusy(false);
    }
  }, [
    busy,
    flowId,
    inspect,
    moveToReauthentication,
    protocolVersion,
    reconcileExpiredDeadline,
    estimatedV2ServerNow,
    anyReadbackActive,
    submitV2Redirect,
  ]);

  return (
    <main className="link-page">
      <div className="link-backdrop" aria-hidden="true" />
      <section className="link-panel" aria-labelledby="line-link-title">
        <header className="link-brand">
          <span className="link-brand-mark"><SafetyCertificateOutlined /></span>
          <span>
            <strong>AI Box</strong>
            <small>安全帳號交接</small>
          </span>
          <Tag bordered={false} className="link-security-tag"><LockOutlined /> 加密保護</Tag>
        </header>

        <div className="link-progress" aria-label="連結進度">
          <span className="is-active">1　公司帳號</span>
          <span className={[
            "ready", "issuing", "waiting-line", "completed", "redirecting",
          ].includes(view) ? "is-active" : ""}>2　確認授權</span>
          <span className={[
            "waiting-line", "completed", "redirecting",
          ].includes(view) ? "is-active" : ""}>3　返回 LINE</span>
        </div>

        <div className="link-content" aria-live="polite">
          {view === "loading" && (
            <div className="link-state link-state-centered">
              <Spin size="large" />
              <Title id="line-link-title" level={2}>正在核對安全連結</Title>
              <Paragraph>請保持這個頁面開啟；系統只會確認必要的帳號與連結狀態。</Paragraph>
            </div>
          )}

          {view === "cancel-reconciling" && (
            <div className="link-state link-state-centered">
              <Spin size="large" />
              <Title id="line-link-title" level={2}>正在核對取消結果</Title>
              <Paragraph>
                取消結果仍在由伺服器核對；本頁不會重複送出取消或確認。
              </Paragraph>
            </div>
          )}

          {view === "deadline-reconciling" && (
            <div className="link-state link-state-centered">
              <Spin size="large" />
              <Title id="line-link-title" level={2}>期限已到，正在重新核對</Title>
              <Paragraph>確認與取消操作已停用，正在向伺服器讀取最新狀態。</Paragraph>
            </div>
          )}

          {view === "login" && (
            <div className="link-state">
              <span className="link-state-icon"><LinkOutlined /></span>
              <Text className="link-eyebrow">IDENTITY CHECK</Text>
              <Title id="line-link-title" level={2}>先確認你的公司帳號</Title>
              <Paragraph className="link-lead">
                登入只用來確認你在 AI Box 的身分與有效 Membership；LINE 不會成為權限來源。
              </Paragraph>
              {message && <Alert type="error" showIcon message={message} />}
              <div className="link-actions">
                <Button type="primary" size="large" loading={busy} onClick={() => void login()}>
                  使用公司帳號繼續 <ArrowRightOutlined />
                </Button>
                {!anyReadbackActive && !contextRecovery && (
                  <Button size="large" disabled={busy} onClick={() => void cancel()}>
                    取消這次連結
                  </Button>
                )}
              </div>
            </div>
          )}

          {view === "ready" && (
            <div className="link-state">
              <span className="link-state-icon is-ready"><CheckCircleOutlined /></span>
              <Text className="link-eyebrow">EXPLICIT CONSENT</Text>
              <Title id="line-link-title" level={2}>確認連結 LINE 帳號</Title>
              <Paragraph className="link-lead">
                完成後，你可以從 LINE 進入 AI Box；可讀取的資料仍完全依照目前 Tenant、Membership 與文件 ACL 決定。
              </Paragraph>

              <div className="link-disclosure">
                <div>
                  <strong>連結對象</strong>
                  <span>將連結至 AI Box 帳號「{accountName}」</span>
                </div>
                <div>
                  <strong>不會擴張權限</strong>
                  <span>LINE 帳號只會連結到目前已登入的 AI Box 身分。</span>
                </div>
                <div>
                  <strong>可以解除連結</strong>
                  <span>之後可由管理介面或管理員解除，不影響原有公司帳號。</span>
                </div>
                {expiry && (
                  <div>
                    <strong>{protocolVersion === "V2" ? "確認期限" : "短效確認"}</strong>
                    <span>{expiry.absolute}</span>
                    <span>{expiry.remaining}</span>
                  </div>
                )}
              </div>

              {message && <Alert type="error" showIcon message={message} />}
              <div className="link-actions">
                <Button
                  type="primary"
                  size="large"
                  loading={busy}
                  disabled={v2DeadlineElapsed}
                  onClick={() => void confirm()}
                >
                  確認並返回 LINE <ArrowRightOutlined />
                </Button>
                <Button size="large" disabled={busy || v2DeadlineElapsed} onClick={() => void cancel()}>
                  取消
                </Button>
              </div>
            </div>
          )}

          {view === "redirecting" && (
            <div className="link-state link-state-centered">
              <Spin size="large" />
              <Title id="line-link-title" level={2}>正在安全返回 LINE</Title>
              <Paragraph>請勿重複送出或關閉頁面。</Paragraph>
            </div>
          )}

          {view === "issuing" && (
            <div className="link-state link-state-centered">
              <Spin size="large" />
              <Title id="line-link-title" level={2}>正在建立 LINE 一次性連結</Title>
              <Paragraph>確認已送出，系統正在處理一次性 Provider 步驟；請勿重複送出。</Paragraph>
            </div>
          )}

          {view === "waiting-line" && (
            <div className="link-state">
              <span className="link-state-icon"><LinkOutlined /></span>
              <Text className="link-eyebrow">WAITING LINE</Text>
              <Title id="line-link-title" level={2}>等待 LINE 回報連結結果</Title>
              <Paragraph className="link-lead">
                一次性連結已交給 LINE；本頁只會讀取既有結果，不會重新簽發或重送確認。
              </Paragraph>
              {expiry && <Paragraph>{expiry.absolute}・{expiry.remaining}</Paragraph>}
              <div className="link-actions">
                <Button type="primary" size="large" onClick={() => void inspect()}>
                  重新核對結果
                </Button>
              </div>
            </div>
          )}

          {view === "completed" && (
            <div className="link-state">
              <span className="link-state-icon is-ready"><CheckCircleOutlined /></span>
              <Text className="link-eyebrow">COMPLETED</Text>
              <Title id="line-link-title" level={2}>LINE 帳號連結已完成</Title>
              <Paragraph className="link-lead">
                狀態：COMPLETED。之後從 LINE 使用 AI Box 時，權限仍依公司帳號與文件 ACL 判定。
              </Paragraph>
            </div>
          )}

          {view === "cancelled" && (
            <div className="link-state">
              <span className="link-state-icon is-muted"><CloseOutlined /></span>
              <Text className="link-eyebrow">CANCELLED</Text>
              <Title id="line-link-title" level={2}>此次 LINE 帳號連結已取消</Title>
              <Paragraph className="link-lead">取消狀態已保存；本頁保留安全查詢能力，只讀取這次操作的結果。</Paragraph>
              <div className="link-actions">
                <Button size="large" onClick={() => void inspect()}>重新核對結果</Button>
              </div>
            </div>
          )}

          {view === "expired" && (
            <div className="link-state">
              <span className="link-state-icon is-muted"><CloseOutlined /></span>
              <Text className="link-eyebrow">EXPIRED</Text>
              <Title id="line-link-title" level={2}>確認期限已結束</Title>
              <Paragraph className="link-lead">伺服器已確認此期限結束，頁面不會延長期限或再次送出確認。</Paragraph>
              {expiry && <Paragraph>{expiry.absolute}</Paragraph>}
            </div>
          )}

          {view === "provider-rejected" && (
            <div className="link-state">
              <span className="link-state-icon is-warning"><CloseOutlined /></span>
              <Text className="link-eyebrow">PROVIDER REJECTED</Text>
              <Title id="line-link-title" level={2}>LINE 未建立連結</Title>
              <Paragraph className="link-lead">LINE 已明確拒絕這次一次性連結；系統不會自動重送。</Paragraph>
            </div>
          )}

          {view === "unknown" && (
            <div className="link-state">
              <span className="link-state-icon is-warning"><ReloadOutlined /></span>
              <Text className="link-eyebrow">RESULT UNKNOWN</Text>
              <Title id="line-link-title" level={2}>連結結果仍無法確認</Title>
              <Paragraph className="link-lead">
                為避免重複建立連結，本頁只會讀取既有結果，不會重新送出確認或要求 LINE 重新簽發。
              </Paragraph>
              {message && <Alert type="warning" showIcon message={message} />}
              <div className="link-actions">
                <Button type="primary" size="large" onClick={() => void inspect()}>
                  重新核對結果
                </Button>
              </div>
            </div>
          )}

          {view === "unavailable" && (
            <div className="link-state">
              <span className="link-state-icon is-warning"><ReloadOutlined /></span>
              <Text className="link-eyebrow">
                {protocolVersion === "V1" ? "TEMPORARILY UNAVAILABLE" : "UNAVAILABLE"}
              </Text>
              <Title id="line-link-title" level={2}>
                {protocolVersion === "V1" ? "暫時無法完成核對" : "目前無法驗證連結狀態"}
              </Title>
              <Paragraph className="link-lead">
                {protocolVersion === "V1"
                  ? (message ?? "服務暫時忙碌，這次連結尚未送出。")
                  : (message ?? "目前缺少可驗證的伺服器狀態；頁面不會推測期限，也不會自動重送任何確認。")}
              </Paragraph>
              <div className="link-actions">
                {flowId !== null && (
                  <Button type="primary" size="large" onClick={() => void inspect()}>
                    {protocolVersion === "V1" ? "重新核對" : "重新核對目前狀態"}
                  </Button>
                )}
                {protocolVersion === "V2" && contextRecovery && flowId !== null && (
                  <Button size="large" loading={busy} onClick={() => void login(true)}>
                    改用公司帳號登入
                  </Button>
                )}
                {protocolVersion === "V1" && (
                  <Button size="large" onClick={() => void cancel()}>取消這次連結</Button>
                )}
              </div>
            </div>
          )}

          {view === "restart" && (
            <div className="link-state">
              <span className="link-state-icon is-muted"><CloseOutlined /></span>
              <Text className="link-eyebrow">FLOW CLOSED</Text>
              <Title id="line-link-title" level={2}>請從 LINE 重新開始</Title>
              <Paragraph className="link-lead">{restartCopy(message)}</Paragraph>
              <div className="link-actions">
                <Button type="primary" size="large" href="/">返回 AI Box</Button>
              </div>
            </div>
          )}
        </div>

        <footer className="link-footer">
          <LockOutlined /> 敏感連結資料不會寫入瀏覽器儲存空間，也不會顯示在此頁面。
        </footer>
      </section>
    </main>
  );
}
