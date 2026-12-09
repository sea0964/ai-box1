import { Alert, Button, Card, Space, Table, Tag, Typography } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";
import { getSecurityEvents, type SecurityEventItem } from "./api";

const time = new Intl.DateTimeFormat("zh-TW", {
  dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Taipei",
});

export default function SecurityEventAdminCard({ accessToken }: { accessToken: string }) {
  const [events, setEvents] = useState<SecurityEventItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const request = useRef(0);
  const latestAccessToken = useRef(accessToken);
  latestAccessToken.current = accessToken;
  const refresh = useCallback(async () => {
    const current = ++request.current;
    setEvents([]);
    setFailed(false);
    setHasMore(false);
    setLoading(true);
    try {
      const result = await getSecurityEvents(latestAccessToken.current);
      if (request.current === current) {
        setEvents(result.events);
        setHasMore(result.has_more);
      }
    } catch {
      if (request.current === current) setFailed(true);
    } finally {
      if (request.current === current) setLoading(false);
    }
  }, []);
  useEffect(() => {
    void refresh();
    return () => { request.current++; };
  }, [refresh]);

  return <Card className="security-event-admin-card" title="權限拒絕紀錄" extra={
    <Button loading={loading} onClick={() => void refresh()}>重新讀取安全事件</Button>
  }>
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
        顯示目前企業最新 50 筆事件，每筆事件數為 1。時間為台灣時間；這是事件紀錄，不代表已觸發警示。
      </Typography.Paragraph>
      {failed && <Alert type="error" showIcon message="安全事件讀取失敗"
        description="請確認管理員登入狀態，或稍後重新讀取。" />}
      <Table<SecurityEventItem> rowKey="event_id" dataSource={events} loading={loading}
        pagination={false} scroll={{ x: 1100 }} size="small"
        locale={{ emptyText: failed ? "目前無法讀取" : "目前沒有權限拒絕紀錄" }}
        columns={[
          { title: "使用者", dataIndex: "user_display_name", render: (name, row) => name ?? row.user_id ?? "無可顯示的使用者" },
          { title: "通道", dataIndex: "channel" },
          { title: "時間", dataIndex: "occurred_at", render: (value: string) => time.format(new Date(value)) },
          { title: "資源類型", dataIndex: "resource_class" },
          { title: "Scope", dataIndex: "requested_scope" },
          { title: "敏感度", dataIndex: "sensitivity" },
          { title: "決策", dataIndex: "decision", render: () => <Tag>DENIED</Tag> },
          { title: "事件數", dataIndex: "count" },
          { title: "嚴重度", dataIndex: "severity" },
        ]} />
      {hasMore && <Typography.Text type="secondary">尚有更早的事件未顯示。</Typography.Text>}
    </Space>
  </Card>;
}
