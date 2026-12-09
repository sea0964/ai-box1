import { CloudSyncOutlined, LinkOutlined, ReloadOutlined } from "@ant-design/icons";
import { Alert, Button, Card, Descriptions, Input, Space, Tag, Typography } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  finalizeGoogleDriveOAuth,
  getGoogleDriveSourceStatus,
  startGoogleDriveOAuth,
  syncGoogleDriveSourceOnce,
  type GoogleDriveSourceStatusResponse,
} from "./api";

const { Paragraph, Text, Title } = Typography;
const POLL_ATTEMPTS = 45;
const POLL_INTERVAL_MS = 2_000;

function statusColor(status: GoogleDriveSourceStatusResponse["sync_status"]) {
  if (status === "HEALTHY") return "success";
  if (status === "AUTH_REQUIRED" || status === "DEGRADED") return "error";
  if (status === "NEVER_SYNCED") return "processing";
  return "default";
}

function wait(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

export default function GoogleDriveSourceAdminCard({ accessToken }: { accessToken: string }) {
  const [source, setSource] = useState<GoogleDriveSourceStatusResponse | null>(null);
  const [busy, setBusy] = useState<"refresh" | "sync" | "oauth" | null>(null);
  const [selectedFolderId, setSelectedFolderId] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const finalizeStarted = useRef(false);

  const refresh = useCallback(async () => {
    const next = await getGoogleDriveSourceStatus(accessToken);
    setSource(next);
    return next;
  }, [accessToken]);

  useEffect(() => {
    void refresh().catch((cause: unknown) => {
      setError(cause instanceof Error ? cause.message : "無法讀取 Google Drive 狀態");
    });
  }, [refresh]);

  useEffect(() => {
    if (
      window.location.pathname !== "/google-drive/oauth/result"
      || finalizeStarted.current
    ) {
      return;
    }
    finalizeStarted.current = true;
    setBusy("oauth");
    setError(null);
    setNotice("正在確認 Google Drive 授權");
    void finalizeGoogleDriveOAuth(accessToken)
      .then((next) => {
        setSource(next);
        setNotice("Google Drive 授權已完成");
        window.history.replaceState({}, "", "/");
      })
      .catch((cause: unknown) => {
        setNotice(null);
        setError(cause instanceof Error ? cause.message : "無法完成 Google Drive 授權");
      })
      .finally(() => setBusy(null));
  }, [accessToken]);

  const beginOAuth = useCallback(async (folderId?: string) => {
    setBusy("oauth");
    setNotice(null);
    setError(null);
    try {
      const result = await startGoogleDriveOAuth(accessToken, folderId);
      const destination = new URL(result.authorization_url);
      if (destination.protocol !== "https:" || destination.hostname !== "accounts.google.com") {
        throw new Error("Google Drive 授權目的地驗證失敗");
      }
      window.location.assign(destination.toString());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法開始 Google Drive 授權");
      setBusy(null);
    }
  }, [accessToken]);

  const refreshNow = useCallback(async () => {
    setBusy("refresh");
    setNotice(null);
    setError(null);
    try {
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法讀取 Google Drive 狀態");
    } finally {
      setBusy(null);
    }
  }, [refresh]);

  const syncOnce = useCallback(async () => {
    if (source === null) return;
    const baselineGeneration = source.sync_generation;
    const baselineStatus = source.sync_status;
    const baselineErrorCode = source.last_error_code;
    let lastObservedErrorCode = baselineErrorCode;
    setBusy("sync");
    setNotice(null);
    setError(null);
    try {
      await syncGoogleDriveSourceOnce(accessToken);
      setNotice("已排入同步，正在確認 Product 狀態");
      for (let attempt = 0; attempt < POLL_ATTEMPTS; attempt += 1) {
        const next = await refresh();
        lastObservedErrorCode = next.last_error_code;
        if (next.sync_status === "AUTH_REQUIRED") {
          setNotice(null);
          setError("Google Drive 需要重新授權，請由管理員恢復授權後再試。");
          return;
        }
        if (next.sync_status === "DEGRADED") {
          if (next.last_error_code === "GOOGLE_DRIVE:DELETE_PENDING") {
            await wait(POLL_INTERVAL_MS);
            continue;
          }
          const isUnchangedBaselineFailure = (
            baselineStatus === "DEGRADED"
            && next.sync_generation === baselineGeneration
            && next.last_error_code === baselineErrorCode
          );
          if (!isUnchangedBaselineFailure) {
            setNotice(null);
            setError(next.last_error_code ?? "Google Drive 同步未完成");
            return;
          }
        }
        if (
          next.sync_generation > baselineGeneration
          && next.sync_status === "HEALTHY"
          && next.freshness_status === "CURRENT"
        ) {
          setNotice("同步完成，知識來源已更新");
          return;
        }
        await wait(POLL_INTERVAL_MS);
      }
      setNotice(null);
      setError(
        lastObservedErrorCode
          ? `尚未確認同步完成（${lastObservedErrorCode}），請重新整理狀態。`
          : "尚未確認同步完成，請重新整理狀態。",
      );
    } catch (cause) {
      setNotice(null);
      setError(cause instanceof Error ? cause.message : "Google Drive 同步操作失敗");
    } finally {
      setBusy(null);
    }
  }, [accessToken, refresh, source]);

  const authorizationRequired = source?.sync_status === "AUTH_REQUIRED";
  const canSync = Boolean(
    source?.configured
    && source.credential_configured
    && !authorizationRequired
    && busy === null,
  );

  return (
    <Card bordered={false}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <div>
          <Text type="secondary">KNOWLEDGE SOURCE</Text>
          <Title level={4} style={{ marginTop: 4 }}>Google Drive</Title>
          <Paragraph style={{ marginBottom: 0 }}>
            顯示 AI Box Product 狀態；憑證與 Runtime 內部資訊不會送到瀏覽器。
          </Paragraph>
        </div>

        {error && <Alert type="error" showIcon message="Google Drive 操作未完成" description={error} />}
        {notice && (
          <Alert
            type={notice === "同步完成，知識來源已更新" ? "success" : "info"}
            showIcon
            message={notice}
          />
        )}

        <Descriptions column={1} size="small">
          <Descriptions.Item label="設定狀態">
            {source?.configured ? "已設定" : "未設定"}
          </Descriptions.Item>
          <Descriptions.Item label="憑證狀態">
            {source?.credential_configured ? "已安全保存" : "尚未就緒"}
          </Descriptions.Item>
          <Descriptions.Item label="選定資料夾">
            {source?.selected_folder_id ?? "—"}
          </Descriptions.Item>
          <Descriptions.Item label="同步狀態">
            <Tag color={statusColor(source?.sync_status ?? "NOT_CONFIGURED")}>
              {source?.sync_status ?? "讀取中"}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label="Freshness">
            {source?.freshness_status ?? "UNKNOWN"}
          </Descriptions.Item>
          <Descriptions.Item label="同步世代">
            {source?.sync_generation ?? "—"}
          </Descriptions.Item>
          <Descriptions.Item label="上次成功同步">
            {source?.last_successful_sync_at ?? "—"}
          </Descriptions.Item>
          <Descriptions.Item label="安全錯誤碼">
            {source?.last_error_code ?? "—"}
          </Descriptions.Item>
        </Descriptions>

        <Space wrap>
          <Button
            icon={<ReloadOutlined />}
            loading={busy === "refresh"}
            disabled={busy !== null && busy !== "refresh"}
            onClick={() => void refreshNow()}
          >
            重新整理狀態
          </Button>
          <Button
            type="primary"
            icon={<CloudSyncOutlined />}
            loading={busy === "sync"}
            disabled={!canSync}
            onClick={() => void syncOnce()}
          >
            同步一次
          </Button>
          {authorizationRequired && (
            <Button
              type="primary"
              icon={<LinkOutlined />}
              loading={busy === "oauth"}
              disabled={busy !== null && busy !== "oauth"}
              onClick={() => void beginOAuth()}
            >
              重新授權 Google Drive
            </Button>
          )}
        </Space>

        {source !== null && !source.configured && (
          <Space.Compact style={{ width: "100%" }}>
            <Input
              aria-label="Google Drive 資料夾 ID"
              value={selectedFolderId}
              maxLength={255}
              placeholder="貼上專用 Demo 資料夾 ID"
              onChange={(event) => setSelectedFolderId(event.target.value)}
            />
            <Button
              type="primary"
              icon={<LinkOutlined />}
              loading={busy === "oauth"}
              disabled={!selectedFolderId.trim() || (busy !== null && busy !== "oauth")}
              onClick={() => void beginOAuth(selectedFolderId.trim())}
            >
              連結 Google Drive
            </Button>
          </Space.Compact>
        )}
      </Space>
    </Card>
  );
}
