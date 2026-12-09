import { SafetyCertificateOutlined, TeamOutlined } from "@ant-design/icons";
import { Card, Divider, Space, Typography } from "antd";
import type { ReactNode } from "react";

import type {
  CurrentKnowledgeBaseResponse,
  CurrentTenantResponse,
  CurrentUserResponse,
} from "../api";
import StatusBadge from "./StatusBadge";

const { Text } = Typography;

export default function WorkspaceContextPanel({
  me,
  tenant,
  knowledgeBase,
  accountControl,
}: {
  me: CurrentUserResponse;
  tenant: CurrentTenantResponse;
  knowledgeBase: CurrentKnowledgeBaseResponse | null;
  accountControl?: ReactNode;
}) {
  return (
    <aside className="aibox-workspace-context" aria-label="工作空間資訊">
      <Card className="aibox-workspace-context-card" bordered={false}>
        <Text className="aibox-workspace-eyebrow">CURRENT WORKSPACE</Text>
        <Text strong className="aibox-workspace-context-title">{tenant.name}</Text>
        <Space size={8} wrap>
          <StatusBadge status={tenant.status} />
          <Text type="secondary">目前 Tenant</Text>
        </Space>
        <Divider />
        <div className="aibox-workspace-context-row">
          <TeamOutlined aria-hidden="true" />
          <div>
            <Text type="secondary">目前使用者：{me.display_name}</Text>
            <div className="aibox-workspace-role-list">
              {me.roles.map((role) => <StatusBadge key={role} status={role} />)}
            </div>
          </div>
        </div>
        <div className="aibox-workspace-context-row">
          <SafetyCertificateOutlined aria-hidden="true" />
          <div>
            <Text type="secondary">企業知識庫</Text>
            <div>
              <Text strong>{knowledgeBase?.name ?? "尚未取得"}</Text>
              {knowledgeBase && <StatusBadge status={knowledgeBase.status} />}
            </div>
          </div>
        </div>
      </Card>
      {accountControl}
    </aside>
  );
}
