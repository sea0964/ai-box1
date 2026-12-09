import { Alert, Button, Card, Space, Tag, Typography } from "antd";
import { useCallback, useEffect, useState } from "react";

import {
  deleteLineIdentityLink,
  getLineIdentityLinkStatus,
} from "./api";

const { Paragraph } = Typography;

export default function LineIdentityLinkCard({ accessToken }: { accessToken: string }) {
  const [linked, setLinked] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [removing, setRemoving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await getLineIdentityLinkStatus(accessToken);
      setLinked(result.linked);
    } catch (cause) {
      setLinked(null);
      setError(cause instanceof Error ? cause.message : "無法取得 LINE 連結狀態");
    } finally {
      setLoading(false);
    }
  }, [accessToken]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const remove = useCallback(async () => {
    setRemoving(true);
    setError(null);
    try {
      await deleteLineIdentityLink(accessToken);
      setLinked(false);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "無法解除 LINE 連結");
    } finally {
      setRemoving(false);
    }
  }, [accessToken]);

  return (
    <Card title="LINE 帳號連結" loading={loading}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {error && <Alert type="error" showIcon message="LINE 連結狀態讀取失敗" description={error} />}
        {linked === true ? (
          <>
            <Tag color="green">LINE 已連結</Tag>
            <Button danger loading={removing} onClick={() => void remove()}>
              解除 LINE 連結
            </Button>
          </>
        ) : linked === false ? (
          <>
            <Tag>尚未連結</Tag>
            <Paragraph style={{ marginBottom: 0 }}>
              請在 LINE 官方帳號傳送「連結帳號」，再依回覆開啟安全連結完成登入與確認。
            </Paragraph>
          </>
        ) : (
          <Tag>連結狀態無法確認</Tag>
        )}
      </Space>
    </Card>
  );
}
