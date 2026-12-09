import {
  ClockCircleOutlined,
  DownloadOutlined,
  FileZipOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import { Alert, Button, Card, Divider, Input, Space, Typography } from "antd";
import { useCallback, useEffect, useRef, useState, type CSSProperties } from "react";

import {
  APIError,
  deliverArtifactDownload,
  downloadCustomerDataExport,
  downloadUsageEvidence,
  type ArtifactDownload,
} from "./api";
import { beginLogin } from "./auth";
import { PENDING_EXPORT_KEY } from "./customerExportPending";

const { Paragraph, Text, Title } = Typography;

type Operation = "customer-data" | "usage-evidence";

function readPendingExport(identityScope: string): string | null {
  try {
    const raw = window.sessionStorage.getItem(PENDING_EXPORT_KEY);
    if (!raw) return null;
    const pending = JSON.parse(raw);
    if (pending.operation === "customer-data" && pending.identityScope === identityScope
      && typeof pending.intent === "string"
      && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu.test(pending.intent)) {
      return pending.intent;
    }
    window.sessionStorage.removeItem(PENDING_EXPORT_KEY);
  } catch { /* Invalid/unavailable browser storage never supplies a proof. */ }
  return null;
}

const optionStyle: CSSProperties = {
  minWidth: 0,
  padding: 22,
  display: "flex",
  flexDirection: "column",
  alignItems: "flex-start",
  gap: 16,
  border: "1px solid #e5eaf2",
  borderRadius: 14,
  background: "#f9fbff",
};

const iconStyle: CSSProperties = {
  width: 44,
  height: 44,
  display: "grid",
  placeItems: "center",
  color: "#2563eb",
  fontSize: 20,
  borderRadius: 12,
  background: "#eaf1ff",
};

function localDateTimeToUtc(value: string): string | null {
  if (!value) return null;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.valueOf())) return null;
  return parsed.toISOString();
}

export default function CustomerDataExportPanel({
  accessToken,
  identityScope,
}: {
  accessToken: string;
  identityScope: string;
}) {
  const [periodStart, setPeriodStart] = useState("");
  const [periodEnd, setPeriodEnd] = useState("");
  const [busy, setBusy] = useState<Operation | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [digest, setDigest] = useState<string | null>(null);
  const [pendingIntent, setPendingIntent] = useState<string | null>(() => readPendingExport(identityScope));
  const abortRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);
  const inFlightRef = useRef(false);

  useEffect(() => {
    setBusy(null);
    setNotice(null);
    setError(null);
    setDigest(null);
    setPendingIntent(readPendingExport(identityScope));
    return () => {
      generationRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      inFlightRef.current = false;
    };
  }, [accessToken, identityScope]);

  const runDownload = useCallback(async (
    operation: Operation,
    request: (signal: AbortSignal) => Promise<ArtifactDownload>,
  ) => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    const generation = generationRef.current + 1;
    generationRef.current = generation;
    const controller = new AbortController();
    abortRef.current = controller;
    setBusy(operation);
    setNotice(null);
    setError(null);
    setDigest(null);
    try {
      const artifact = await request(controller.signal);
      if (controller.signal.aborted || generationRef.current !== generation) return;
      if (operation === "customer-data") {
        window.sessionStorage.removeItem(PENDING_EXPORT_KEY);
        setPendingIntent(null);
      }
      deliverArtifactDownload(artifact);
      setDigest(artifact.sha256);
      setNotice(`${artifact.filename} 已交由瀏覽器下載。`);
    } catch (cause) {
      if (controller.signal.aborted || generationRef.current !== generation) return;
      if (operation === "customer-data" && cause instanceof APIError
        && cause.code === "CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" && cause.reauthIntent) {
        try {
          window.sessionStorage.setItem(PENDING_EXPORT_KEY, JSON.stringify({
            operation: "customer-data", identityScope, intent: cause.reauthIntent,
          }));
          setPendingIntent(cause.reauthIntent);
          await beginLogin({ forceReauthentication: true });
        } catch {
          setError("重新登入未完成；待匯出操作不會自動執行，請重新操作。");
        }
        return;
      }
      setError(
        cause instanceof APIError
          ? cause.message
          : "資料下載未完成，請稍後重新操作。",
      );
    } finally {
      if (generationRef.current === generation) {
        abortRef.current = null;
        inFlightRef.current = false;
        setBusy(null);
      }
    }
  }, [identityScope]);

  const exportCustomerData = useCallback(() => {
    void runDownload(
      "customer-data",
      (signal) => downloadCustomerDataExport(accessToken, signal, pendingIntent ?? undefined),
    );
  }, [accessToken, pendingIntent, runDownload]);

  const exportUsageEvidence = useCallback(() => {
    const startUtc = localDateTimeToUtc(periodStart);
    const endUtc = localDateTimeToUtc(periodEnd);
    if (
      startUtc === null
      || endUtc === null
      || new Date(startUtc).valueOf() >= new Date(endUtc).valueOf()
    ) {
      setNotice(null);
      setDigest(null);
      setError("請填寫有效的使用期間，結束時間必須晚於開始時間。");
      return;
    }
    void runDownload(
      "usage-evidence",
      (signal) => downloadUsageEvidence(startUtc, endUtc, accessToken, signal),
    );
  }, [accessToken, periodEnd, periodStart, runDownload]);

  const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Taipei";

  return (
    <Card bordered={false} styles={{ body: { padding: "clamp(22px, 3vw, 32px)" } }}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <div className="aibox-export-intro">
          <span className="aibox-workspace-eyebrow">CONTROLLED EXPORT</span>
          <Title level={3} style={{ margin: "8px 0 6px", color: "#12213a" }}>
            帶走你的企業資料與使用證據
          </Title>
          <Paragraph style={{ maxWidth: 720, marginBottom: 0 }}>
            產生範圍固定為目前 Tenant。檔案不會保存在瀏覽器歷史，也不會顯示內容預覽。
          </Paragraph>
        </div>

        {error && (
          <Alert type="error" showIcon message="資料匯出未完成" description={error} />
        )}
        {notice && <Alert type="success" showIcon message={notice} />}
        {pendingIntent && <Alert type="info" showIcon message="已保留待匯出操作，請再次確認匯出。" />}
        {digest && (
          <Alert
            aria-label="下載檔案 SHA-256"
            type="success"
            showIcon
            icon={<SafetyCertificateOutlined />}
            message="下載檔案 SHA-256"
            description={(
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Text code copyable={{ text: digest }} style={{ overflowWrap: "anywhere" }}>
                  {digest}
                </Text>
                <Text type="secondary">
                  此值僅代表瀏覽器收到的檔案，不代表已完成伺服器證據比對。
                </Text>
              </Space>
            )}
          />
        )}

        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(280px, 1fr))", gap: 16 }}>
          <section style={optionStyle} aria-labelledby="customer-data-export-title">
            <div style={iconStyle}><FileZipOutlined /></div>
            <div style={{ flex: 1 }}>
              <Title level={4} id="customer-data-export-title">客戶資料匯出</Title>
              <Paragraph>
                產生可攜 ZIP，包含目前 Tenant 的正式資料與完整性 manifest。
              </Paragraph>
            </div>
            <Button
              type="primary"
              icon={<DownloadOutlined />}
              loading={busy === "customer-data"}
              disabled={busy !== null && busy !== "customer-data"}
              onClick={exportCustomerData}
            >
              {pendingIntent ? "確認並下載客戶資料" : "產生並下載客戶資料"}
            </Button>
          </section>

          <section style={optionStyle} aria-labelledby="usage-evidence-export-title">
            <div style={{ ...iconStyle, color: "#7c3aed", background: "#f1eefe" }}>
              <ClockCircleOutlined />
            </div>
            <div style={{ flex: 1 }}>
              <Title level={4} id="usage-evidence-export-title">使用證據報告</Title>
              <Paragraph>
                依指定期間產生可驗證 JSON。輸入採目前裝置時區 {timeZone}，送出時轉為 UTC。
              </Paragraph>
            </div>
            <div style={{ width: "100%", display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 10 }}>
              <label>
                <Text style={{ display: "block", marginBottom: 6, fontSize: 12, fontWeight: 600 }}>
                  開始時間
                </Text>
                <Input
                  type="datetime-local"
                  aria-label="使用期間開始時間"
                  value={periodStart}
                  disabled={busy !== null}
                  onChange={(event) => setPeriodStart(event.target.value)}
                />
              </label>
              <label>
                <Text style={{ display: "block", marginBottom: 6, fontSize: 12, fontWeight: 600 }}>
                  結束時間
                </Text>
                <Input
                  type="datetime-local"
                  aria-label="使用期間結束時間"
                  value={periodEnd}
                  disabled={busy !== null}
                  onChange={(event) => setPeriodEnd(event.target.value)}
                />
              </label>
            </div>
            <Divider />
            <Button
              type="primary"
              icon={<DownloadOutlined />}
              loading={busy === "usage-evidence"}
              disabled={busy !== null && busy !== "usage-evidence"}
              onClick={exportUsageEvidence}
            >
              產生並下載使用證據
            </Button>
          </section>
        </div>
      </Space>
    </Card>
  );
}
