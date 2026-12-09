import {
  CloudOutlined,
  DatabaseOutlined,
  HomeOutlined,
  LogoutOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import { Avatar, Button, Layout, Menu, Space, Typography } from "antd";
import { useEffect, useState, type ReactNode } from "react";

import type { WorkspaceCapability, WorkspaceViewId } from "../capabilities";

const { Content, Header, Sider } = Layout;
const { Text } = Typography;

function capabilityIcon(capability: WorkspaceCapability): ReactNode {
  if (capability.icon === "knowledge") return <DatabaseOutlined />;
  if (capability.icon === "google-drive") return <CloudOutlined />;
  return <HomeOutlined />;
}

export default function AppShell({
  capabilities,
  activeView,
  tenantName,
  userName,
  primaryRole,
  refreshing,
  onNavigate,
  onRefresh,
  onLogout,
  notice,
  children,
  contextPanel,
}: {
  capabilities: readonly WorkspaceCapability[];
  activeView: WorkspaceViewId;
  tenantName: string;
  userName: string;
  primaryRole: string;
  refreshing: boolean;
  onNavigate: (view: WorkspaceViewId) => void;
  onRefresh: () => void;
  onLogout: () => void;
  notice?: ReactNode;
  children: ReactNode;
  contextPanel: ReactNode;
}) {
  const [responsiveCollapsed, setResponsiveCollapsed] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 1099px)").matches,
  );
  const [manualCollapsed, setManualCollapsed] = useState(false);

  useEffect(() => {
    const media = window.matchMedia("(max-width: 1099px)");
    const update = (event: MediaQueryListEvent | MediaQueryList) => {
      setResponsiveCollapsed(event.matches);
    };
    update(media);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  const collapsed = responsiveCollapsed || manualCollapsed;

  return (
    <Layout className="aibox-workspace-shell">
      <Sider
        className="aibox-workspace-sidebar"
        width={232}
        collapsedWidth={72}
        collapsed={collapsed}
        onCollapse={(next) => {
          if (!responsiveCollapsed) setManualCollapsed(next);
        }}
        collapsible
        trigger={responsiveCollapsed ? null : undefined}
        theme="dark"
      >
        <div className="aibox-workspace-brand" aria-label="AI Box">
          <div className="aibox-workspace-brand-mark">AI</div>
          <div className="aibox-workspace-brand-copy">
            <Text strong className="aibox-workspace-brand-name">AI Box</Text>
            <Text>Enterprise Knowledge</Text>
          </div>
        </div>
        <div className="aibox-workspace-tenant">
          <Text ellipsis title={tenantName}>{tenantName}</Text>
          <span>目前工作空間</span>
        </div>
        <nav aria-label="AI Box 工作台">
          <Menu
            mode="inline"
            theme="dark"
            selectedKeys={[activeView]}
            onClick={({ key }) => onNavigate(key as WorkspaceViewId)}
            items={capabilities.map((capability) => ({
              key: capability.id,
              icon: capabilityIcon(capability),
              label: (
                <span aria-current={capability.id === activeView ? "page" : undefined}>
                  {capability.label}
                </span>
              ),
            }))}
          />
        </nav>
      </Sider>

      <Layout className="aibox-workspace-stage">
        <Header className="aibox-workspace-topbar">
          <div className="aibox-workspace-topbar-tenant">
            <Text type="secondary">目前 Tenant</Text>
            <Text strong>{tenantName}</Text>
          </div>
          <Space size={12}>
            <Button
              className="aibox-workspace-icon-button"
              aria-label="重新整理工作空間"
              icon={<ReloadOutlined />}
              loading={refreshing}
              onClick={onRefresh}
            />
            <Avatar className="aibox-workspace-avatar">
              {userName.trim().slice(0, 1).toUpperCase() || "A"}
            </Avatar>
            <div className="aibox-workspace-user">
              <Text strong>{userName}</Text>
              <Text type="secondary">{primaryRole}</Text>
            </div>
            <Button
              aria-label="登出本機 Session"
              icon={<LogoutOutlined />}
              onClick={onLogout}
            />
          </Space>
        </Header>

        <Content className="aibox-workspace-content">
          {notice && <div className="aibox-workspace-notice">{notice}</div>}
          <div className="aibox-workspace-grid">
            <main className="aibox-workspace-main">{children}</main>
            {contextPanel}
          </div>
        </Content>
      </Layout>
    </Layout>
  );
}
