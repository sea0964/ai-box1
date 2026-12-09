import {
  ApiOutlined,
  CheckCircleOutlined,
  CloudSyncOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Input,
  InputNumber,
  Space,
  Tag,
  Typography,
} from "antd";
import { useCallback, useEffect, useState } from "react";

import {
  getModelProviderConfiguration,
  rebindModelProvider,
  updateModelProviderConfiguration,
  validateModelProvider,
  type ModelProviderConfigurationResponse,
} from "./api";

const { Paragraph, Text, Title } = Typography;

function statusColor(status: ModelProviderConfigurationResponse["runtime_status"]) {
  if (status === "VALID") return "success";
  if (status === "FAILED") return "error";
  if (status === "PENDING") return "processing";
  return "default";
}

export default function ModelProviderAdminCard({ accessToken }: { accessToken: string }) {
  const [status, setStatus] = useState<ModelProviderConfigurationResponse | null>(null);
  const [baseUrl, setBaseUrl] = useState("");
  const [modelName, setModelName] = useState("ai-box");
  const [endpointModelName, setEndpointModelName] = useState("ai-box");
  const [contextSize, setContextSize] = useState(200_000);
  const [maxOutputTokens, setMaxOutputTokens] = useState(4096);
  const [apiKey, setApiKey] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    const next = await getModelProviderConfiguration(accessToken);
    setStatus(next);
    if (next.configured) {
      setBaseUrl(next.base_url ?? "");
      setModelName(next.model_name ?? "ai-box");
      setEndpointModelName(next.endpoint_model_name ?? next.model_name ?? "ai-box");
      setContextSize(next.context_size ?? 200_000);
      setMaxOutputTokens(next.max_output_tokens ?? 4096);
    }
  }, [accessToken]);

  useEffect(() => {
    void refresh().catch((cause: unknown) => {
      setError(cause instanceof Error ? cause.message : "無法讀取模型 Provider 設定");
    });
  }, [refresh]);

  const save = useCallback(async () => {
    const requestKey = apiKey;
    setApiKey("");
    setBusy("save");
    setError(null);
    setNotice(null);
    try {
      await updateModelProviderConfiguration({
        base_url: baseUrl.trim(),
        model_name: modelName.trim(),
        endpoint_model_name: endpointModelName.trim(),
        context_size: contextSize,
        max_output_tokens: maxOutputTokens,
        ...(requestKey ? { api_key: requestKey } : {}),
      }, accessToken);
      setNotice("設定已排入處理");
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法更新模型 Provider");
    } finally {
      setBusy(null);
    }
  }, [accessToken, apiKey, baseUrl, contextSize, endpointModelName, maxOutputTokens, modelName, refresh]);

  const operate = useCallback(async (action: "validate" | "rebind") => {
    setBusy(action);
    setError(null);
    setNotice(null);
    try {
      if (action === "validate") {
        await validateModelProvider(accessToken);
        setNotice("驗證已排入處理");
      } else {
        await rebindModelProvider(accessToken);
        setNotice("Runtime 重綁已排入處理");
      }
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "模型 Provider 操作失敗");
    } finally {
      setBusy(null);
    }
  }, [accessToken, refresh]);

  const canSave = Boolean(
    baseUrl.trim()
    && modelName.trim()
    && endpointModelName.trim()
    && contextSize > 0
    && maxOutputTokens > 0
    && maxOutputTokens <= contextSize
    && (status?.api_key_configured || apiKey),
  );

  return (
    <Card className="provider-card" bordered={false}>
      <div className="provider-card-heading">
        <div className="provider-card-symbol"><ApiOutlined /></div>
        <div>
          <Text className="provider-eyebrow">AI RUNTIME CONTROL</Text>
          <Title level={4}>模型 Provider</Title>
          <Paragraph>
            由 AI Box 保存設定並自動套用到 Runtime；API Key 僅能寫入或輪換，無法讀回。
          </Paragraph>
        </div>
        <Tag color={statusColor(status?.runtime_status ?? "UNVERIFIED")}>
          {status?.runtime_status ?? "讀取中"}
        </Tag>
      </div>

      {error && <Alert type="error" showIcon message="操作失敗" description={error} />}
      {notice && <Alert type="success" showIcon message={notice} />}

      <div className="provider-grid">
        <div className="provider-fields">
          <label>
            <span>Base URL</span>
            <Input
              aria-label="Base URL"
              value={baseUrl}
              placeholder="https://provider.example.com/v1"
              onChange={(event) => setBaseUrl(event.target.value)}
            />
          </label>
          <label>
            <span>模型名稱</span>
            <Input
              aria-label="模型名稱"
              value={modelName}
              maxLength={128}
              disabled={Boolean(status?.configured)}
              onChange={(event) => setModelName(event.target.value)}
            />
            {status?.configured && <Text type="secondary">已套用的 Workflow 使用此名稱；請在下方調整上游模型名稱。</Text>}
          </label>
          <label>
            <span>上游模型名稱</span>
            <Input
              aria-label="上游模型名稱"
              value={endpointModelName}
              maxLength={128}
              placeholder="例如 auto/best-chat"
              onChange={(event) => setEndpointModelName(event.target.value)}
            />
            <Text type="secondary">實際傳給上游 API 的模型／路由；可與 Dify 使用的模型名稱不同。</Text>
          </label>
          <label>
            <span>Context Size</span>
            <InputNumber
              aria-label="Context Size"
              value={contextSize}
              min={1}
              max={2_000_000}
              onChange={(value) => setContextSize(value ?? 0)}
            />
          </label>
          <label>
            <span>Max Output Tokens</span>
            <InputNumber
              aria-label="Max Output Tokens"
              value={maxOutputTokens}
              min={1}
              max={contextSize || 1}
              onChange={(value) => setMaxOutputTokens(value ?? 0)}
            />
          </label>
          <label className="provider-secret-field">
            <span>API Key</span>
            <Input.Password
              aria-label="API Key"
              value={apiKey}
              autoComplete="new-password"
              placeholder={status?.api_key_configured ? "留空以保留目前 Key" : "首次設定必填"}
              onChange={(event) => setApiKey(event.target.value)}
            />
            <Text type="secondary">
              {status?.api_key_configured ? "API Key 已設定" : "API Key 尚未設定"}
            </Text>
          </label>
        </div>

        <div className="provider-state-panel">
          <Descriptions column={1} size="small" colon={false}>
            <Descriptions.Item label="Provider">OpenAI-compatible</Descriptions.Item>
            <Descriptions.Item label="Runtime">Dify 1.17.0</Descriptions.Item>
            <Descriptions.Item label="待處理變更">
              {status?.pending_change ? "是" : "否"}
            </Descriptions.Item>
            <Descriptions.Item label="上次操作">
              {status?.last_operation ?? "—"}
            </Descriptions.Item>
            <Descriptions.Item label="上次驗證">
              {status?.last_validated_at ?? "—"}
            </Descriptions.Item>
          </Descriptions>
          <div className="provider-boundary-note">
            <SafetyCertificateOutlined />
            <span>AI Box SecretStore 是唯一設定來源；Runtime 可隨時重建。</span>
          </div>
        </div>
      </div>

      <Space wrap className="provider-actions">
        <Button
          type="primary"
          icon={<CloudSyncOutlined />}
          loading={busy === "save"}
          disabled={!canSave || busy !== null && busy !== "save"}
          onClick={() => void save()}
        >
          儲存並套用
        </Button>
        <Button
          icon={<CheckCircleOutlined />}
          loading={busy === "validate"}
          disabled={!status?.configured || busy !== null && busy !== "validate"}
          onClick={() => void operate("validate")}
        >
          驗證設定
        </Button>
        <Button
          loading={busy === "rebind"}
          disabled={!status?.configured || busy !== null && busy !== "rebind"}
          onClick={() => void operate("rebind")}
        >
          重建 Runtime 綁定
        </Button>
      </Space>
    </Card>
  );
}
