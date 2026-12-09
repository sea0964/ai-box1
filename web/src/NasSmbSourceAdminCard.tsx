import { HddOutlined, ReloadOutlined, SaveOutlined, SyncOutlined } from "@ant-design/icons";
import { Alert, Button, Card, Checkbox, Descriptions, Input, Select, Space, Tag, Typography } from "antd";
import { useCallback, useEffect, useState } from "react";

import {
  APIError,
  createNasSmbSourceConfiguration,
  getNasSmbSourceStatus,
  syncNasSmbSourceOnce,
  type CurrentKnowledgeBaseResponse,
  type NasSmbSourceStatusResponse,
  getNasAclPolicy, mutateNasAclPolicy, type NasAclResponse, type NasAclSubject,
} from "./api";
import { beginLogin } from "./auth";

const { Paragraph, Text, Title } = Typography;
const POLL_ATTEMPTS = 45;
const POLL_INTERVAL_MS = 2_000;

function statusColor(status: NasSmbSourceStatusResponse["sync_status"]) {
  if (status === "HEALTHY") return "success";
  if (status === "AUTH_REQUIRED" || status === "DEGRADED") return "error";
  if (status === "NEVER_SYNCED") return "processing";
  return "default";
}

function syncStatusLabel(status: NasSmbSourceStatusResponse["sync_status"]) {
  return {
    NOT_CONFIGURED: "尚未設定",
    NEVER_SYNCED: "尚未同步",
    HEALTHY: "正常",
    DEGRADED: "需要注意",
    AUTH_REQUIRED: "需要重新設定憑證",
  }[status];
}

function freshnessLabel(status: NasSmbSourceStatusResponse["freshness_status"]) {
  return {
    UNKNOWN: "尚未確認",
    CURRENT: "最新",
    STALE: "需要更新",
  }[status];
}

function formatTimestamp(value: string | null | undefined) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.valueOf())) return "—";
  return new Intl.DateTimeFormat("zh-TW", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(parsed);
}

function wait(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

export default function NasSmbSourceAdminCard({
  accessToken,
  knowledgeBase,
}: {
  accessToken: string;
  knowledgeBase: CurrentKnowledgeBaseResponse | null;
}) {
  const [source, setSource] = useState<NasSmbSourceStatusResponse | null>(null);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState<"configure" | "refresh" | "sync" | "acl" | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [policy, setPolicy] = useState<NasAclResponse | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [replaceLegacy, setReplaceLegacy] = useState(false);
  const [policyError, setPolicyError] = useState<string | null>(null);
  const applyPolicy = useCallback((next: NasAclResponse) => {
    setPolicy(next);
    setSelected((next.draft ?? next.effective)?.subjects.map(s => `${s.subject_type}:${s.subject_id}`) ?? []);
    setReplaceLegacy(false);
  }, []);
  useEffect(() => {
    let current = true;
    setPolicy(null);
    setSelected([]);
    setReplaceLegacy(false);
    setPolicyError(null);
    if (source?.configured) {
      void getNasAclPolicy(accessToken).then(next => {
        if (current) applyPolicy(next);
      }).catch((cause: unknown) => {
        if (current) setPolicyError(cause instanceof Error ? cause.message : "無法讀取資料區政策");
      });
    }
    return () => { current = false; };
  }, [accessToken, source?.source_id, source?.configured, applyPolicy]);

  const changePolicy = async (operation: "draft" | "activate" | "revoke") => {
    if (!policy) return;
    setBusy("acl");
    setPolicyError(null);
    const subjects = selected.map(value => {
      const [subject_type, subject_id] = value.split(":");
      return { subject_type, subject_id } as NasAclSubject;
    });
    const payload = operation === "draft"
      ? { expected_version: policy.expected_version, subjects }
      : operation === "activate"
        ? { expected_version: policy.draft!.policy_version,
          legacy_resolution: replaceLegacy ? "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS" : "NONE" }
        : { expected_version: policy.effective!.policy_version };
    try {
      applyPolicy(await mutateNasAclPolicy(operation, payload, accessToken));
    } catch (cause) {
      if (operation === "activate" && cause instanceof APIError && cause.status === 403
          && cause.code === "SOURCE_ACL_POLICY_REAUTH_REQUIRED") {
        try {
          await beginLogin({ forceReauthentication: true });
        } catch (loginError) {
          setPolicyError(loginError instanceof Error ? loginError.message : "重新登入未完成，請再試一次。");
        }
        return;
      }
      setPolicyError(cause instanceof Error ? cause.message : "資料區政策操作未完成");
    } finally {
      setBusy(null);
    }
  };
  const draftMatchesSelection = Boolean(policy?.draft && JSON.stringify([...selected].sort()) ===
    JSON.stringify(policy.draft.subjects.map(s => `${s.subject_type}:${s.subject_id}`).sort()));

  const refresh = useCallback(async () => {
    const next = await getNasSmbSourceStatus(accessToken);
    setSource(next);
    return next;
  }, [accessToken]);

  useEffect(() => {
    void refresh().catch((cause: unknown) => {
      setError(cause instanceof Error ? cause.message : "無法讀取 NAS / SMB 狀態");
    });
  }, [refresh]);

  const refreshNow = useCallback(async () => {
    setBusy("refresh");
    setError(null);
    setNotice(null);
    try {
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法讀取 NAS / SMB 狀態");
    } finally {
      setBusy(null);
    }
  }, [refresh]);

  const configure = useCallback(async () => {
    if (knowledgeBase === null || password.length < 1) return;
    setBusy("configure");
    setError(null);
    setNotice(null);
    try {
      const next = await createNasSmbSourceConfiguration(
        { knowledge_base_id: knowledgeBase.knowledge_base_id, password },
        accessToken,
      );
      setSource(next);
      setPassword("");
      setNotice("NAS / SMB 設定已安全保存");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法保存 NAS / SMB 設定");
    } finally {
      setBusy(null);
    }
  }, [accessToken, knowledgeBase, password]);

  const syncOnce = useCallback(async () => {
    if (source === null) return;
    const baselineGeneration = source.sync_generation;
    const baselineStatus = source.sync_status;
    const baselineErrorCode = source.last_error_code;
    let lastObservedErrorCode = baselineErrorCode;
    setBusy("sync");
    setError(null);
    setNotice(null);
    try {
      await syncNasSmbSourceOnce(accessToken);
      setNotice("已排入同步，正在確認 Product 狀態");
      for (let attempt = 0; attempt < POLL_ATTEMPTS; attempt += 1) {
        const next = await refresh();
        lastObservedErrorCode = next.last_error_code;
        if (next.sync_status === "AUTH_REQUIRED") {
          setNotice(null);
          setError("NAS / SMB 憑證需要由管理員重新設定。");
          return;
        }
        if (next.sync_status === "DEGRADED") {
          const unchangedBaselineFailure = (
            baselineStatus === "DEGRADED"
            && next.sync_generation === baselineGeneration
            && next.last_error_code === baselineErrorCode
          );
          if (!unchangedBaselineFailure) {
            setNotice(null);
            setError(next.last_error_code ?? "NAS / SMB 同步未完成");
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
      setError(cause instanceof Error ? cause.message : "NAS / SMB 同步操作失敗");
    } finally {
      setBusy(null);
    }
  }, [accessToken, refresh, source]);

  const canSync = Boolean(
    source?.configured
    && source.credential_configured
    && source.sync_status !== "AUTH_REQUIRED"
    && busy === null,
  );

  return (
    <Card bordered={false}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <div>
          <Text type="secondary">KNOWLEDGE SOURCE</Text>
          <Title level={4} style={{ marginTop: 4 }}><HddOutlined /> NAS / SMB</Title>
          <Paragraph style={{ marginBottom: 0 }}>
            客戶操作只在 AI Box 完成；連線憑證不會回傳或顯示在瀏覽器。
          </Paragraph>
        </div>

        {error && <Alert type="error" showIcon message="NAS / SMB 操作未完成" description={error} />}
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
          <Descriptions.Item label="同步狀態">
            <Tag color={statusColor(source?.sync_status ?? "NOT_CONFIGURED")}>
              {source ? syncStatusLabel(source.sync_status) : "讀取中"}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label="資料狀態">
            {source ? freshnessLabel(source.freshness_status) : "讀取中"}
          </Descriptions.Item>
          <Descriptions.Item label="上次成功同步">
            {formatTimestamp(source?.last_successful_sync_at)}
          </Descriptions.Item>
        </Descriptions>

        {source !== null && !source.configured && (
          <Space direction="vertical" size="small" style={{ width: "100%" }}>
            <Text>目前知識庫：{knowledgeBase?.name ?? "尚未取得"}</Text>
            <Input.Password
              aria-label="NAS / SMB 密碼"
              value={password}
              maxLength={1024}
              autoComplete="new-password"
              onChange={(event) => setPassword(event.target.value)}
            />
            <Button
              type="primary"
              icon={<SaveOutlined />}
              loading={busy === "configure"}
              disabled={knowledgeBase === null || password.length < 1 || busy !== null}
              onClick={() => void configure()}
            >
              儲存設定
            </Button>
          </Space>
        )}

        {source?.configured && <Space direction="vertical" size="small" style={{ width: "100%" }}>
          <Title level={5}>資料區存取</Title>
          <Text type="secondary">草稿不會改變目前權限。啟用後，只有選定對象可以查詢此 NAS 資料區。</Text>
          {policyError && <Alert type="error" showIcon message="資料區政策操作未完成" description={policyError} />}
          {policy && <>
            <Tag color={policy.effective?.status === "ACTIVE" ? "success" : "default"}>
              {policy.effective?.status === "ACTIVE" ? "存取政策已啟用"
                : policy.effective?.status === "REVOKED" ? "已停止此資料區查詢" : "沿用既有文件權限"}
            </Tag>
            {policy.draft && <Text>草稿尚未生效</Text>}
            {policy.catalog_truncated && <Alert type="warning" showIcon
              message="存取對象清單超過目前顯示上限，請先由維運協助確認；不代表其他身分不存在。" />}
            <Select mode="multiple" aria-label="可存取對象" value={selected}
              style={{ width: "100%" }} maxCount={100} optionFilterProp="label"
              disabled={busy !== null || policy.catalog_truncated}
              onChange={setSelected}
              options={policy.catalog.map(s => ({ value: `${s.subject_type}:${s.subject_id}`,
                label: `${s.display_name}（${{ MEMBERSHIP: "成員", DEPARTMENT: "部門", ROLE: "角色" }[s.subject_type]}）` }))} />
            {policy.requires_legacy_resolution && <>
              <Alert type="warning" showIcon message={`啟用將取代此來源全部現有文件權限（${policy.legacy_unclassified_grant_count} 筆）。`} />
              <Checkbox checked={replaceLegacy} disabled={busy !== null}
                onChange={event => setReplaceLegacy(event.target.checked)}>
                我確認以資料區政策取代此來源全部現有文件權限
              </Checkbox>
            </>}
            <Space wrap>
              <Button disabled={busy !== null || policy.catalog_truncated} onClick={() => void changePolicy("draft")}>
                儲存存取草稿
              </Button>
              <Button type="primary" disabled={busy !== null || policy.catalog_truncated || !draftMatchesSelection
                || !policy.draft?.subjects.length || (policy.requires_legacy_resolution && !replaceLegacy)}
                onClick={() => void changePolicy("activate")}>啟用存取政策</Button>
              <Button danger disabled={busy !== null || policy.effective?.status !== "ACTIVE"}
                onClick={() => void changePolicy("revoke")}>停止此資料區查詢</Button>
            </Space>
          </>}
          <Button disabled={busy !== null} onClick={() => {
            setBusy("acl"); setPolicyError(null);
            void getNasAclPolicy(accessToken).then(applyPolicy).catch((cause: unknown) =>
              setPolicyError(cause instanceof Error ? cause.message : "無法讀取資料區政策"))
              .finally(() => setBusy(null));
          }}>重新讀取存取政策</Button>
        </Space>}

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
            icon={<SyncOutlined />}
            loading={busy === "sync"}
            disabled={!canSync}
            onClick={() => void syncOnce()}
          >
            同步一次
          </Button>
        </Space>
      </Space>
    </Card>
  );
}
