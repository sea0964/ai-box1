import { LoginOutlined, ReloadOutlined } from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  ConfigProvider,
  Descriptions,
  Input,
  Layout,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import type { User } from "oidc-client-ts";
import { useCallback, useEffect, useState } from "react";

import {
  APIError,
  apiGet,
  claimTenantAdminEnrollment,
  getCurrentKnowledgeBase,
  type CurrentKnowledgeBaseResponse,
  type CurrentTenantResponse,
  type CurrentUserResponse,
  type DeploymentMode,
  type HealthResponse,
  type VersionResponse,
} from "./api";
import {
  authRenewalController,
  beginLogin,
  localLogout,
  userManager,
} from "./auth";
import type { AuthRenewalState } from "./authRenewal";
import LineAccountLinkPage from "./LineAccountLinkPage";
import GoogleDriveSourceAdminCard from "./GoogleDriveSourceAdminCard";
import NasSmbSourceAdminCard from "./NasSmbSourceAdminCard";
import LineIdentityLinkCard from "./LineIdentityLinkCard";
import ManualUploadDemoCard from "./ManualUploadDemoCard";
import ReminderCard from "./ReminderCard";
import ModelProviderAdminCard from "./ModelProviderAdminCard";
import HomeWorkspace from "./HomeWorkspace";
import CustomerDataExportPanel from "./CustomerDataExportPanel";
import { clearPendingCustomerExport } from "./customerExportPending";
import { readPendingManualUploadDelete } from "./manualUploadDeletePending";
import SecurityEventAdminCard from "./SecurityEventAdminCard";
import { visibleWorkspaceCapabilities, type WorkspaceViewId } from "./capabilities";
import AppShell from "./ui/AppShell";
import PageHeader from "./ui/PageHeader";
import WorkspaceContextPanel from "./ui/WorkspaceContextPanel";
import { aiBoxWorkspaceTheme } from "./ui/theme";
import {
  LINE_ACCOUNT_LINK_PATH,
  LINE_ACCOUNT_LINK_RESULT_PATH,
} from "./lineAccountLinkEntry";

const { Header, Content } = Layout;
const { Title, Text, Paragraph } = Typography;

const BOOTSTRAP_REQUIRED_DETAIL =
  "Deployment is not bootstrapped; authenticated identity may perform one-time bootstrap";
const UNLINKED_IDENTITY_DETAIL = "Authenticated identity is not linked to an AI Box user";
const PUBLIC_DEMO_MODE = import.meta.env.VITE_PUBLIC_DEMO_MODE === "true";

async function readHealth(): Promise<HealthResponse> {
  const response = await fetch("/api/v1/health");
  if (response.status !== 200 && response.status !== 503) {
    throw new Error(`Core health request failed (${response.status})`);
  }
  return (await response.json()) as HealthResponse;
}

function HealthTags({ health }: { health: HealthResponse }) {
  return (
    <Space direction="vertical">
      <Tag>{health.status}</Tag>
      <Space wrap>
        {Object.entries(health.checks).map(([name, ok]) => (
          <Tag key={name}>{name}: {ok ? "OK" : "FAILED"}</Tag>
        ))}
      </Space>
    </Space>
  );
}

function deploymentModeLabel(mode: DeploymentMode): string {
  if (mode === "CUSTOMER_OWNED_CLOUD_PRIVATE") {
    return "Customer-owned Cloud Private";
  }
  return "On-site";
}

export default function App({
  lineAccountLinkInitialError,
}: {
  lineAccountLinkInitialError: string | null;
}) {
  if (
    window.location.pathname === LINE_ACCOUNT_LINK_PATH
    || window.location.pathname === LINE_ACCOUNT_LINK_RESULT_PATH
  ) {
    return (
      <LineAccountLinkPage
        initialError={lineAccountLinkInitialError}
        forceRestart={window.location.pathname === LINE_ACCOUNT_LINK_RESULT_PATH}
      />
    );
  }
  return <CoreApplication />;
}

function CoreApplication() {
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [user, setUser] = useState<User | null>(null);
  const [authRenewalState, setAuthRenewalState] = useState<AuthRenewalState>("IDLE");
  const [me, setMe] = useState<CurrentUserResponse | null>(null);
  const [tenant, setTenant] = useState<CurrentTenantResponse | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [runtimeHealth, setRuntimeHealth] = useState<HealthResponse | null>(null);
  const [version, setVersion] = useState<VersionResponse | null>(null);
  const [identityError, setIdentityError] = useState<string | null>(null);
  const [systemError, setSystemError] = useState<string | null>(null);
  const [bootstrapEligible, setBootstrapEligible] = useState(false);
  const [enrollmentEligible, setEnrollmentEligible] = useState(false);
  const [enrollmentInvitationId, setEnrollmentInvitationId] = useState("");
  const [enrollmentClaimToken, setEnrollmentClaimToken] = useState("");
  const [enrollmentError, setEnrollmentError] = useState<string | null>(null);
  const [enrollmentSubmitting, setEnrollmentSubmitting] = useState(false);
  const [publicView, setPublicView] = useState<WorkspaceViewId>(() => (
    window.location.pathname === "/google-drive/oauth/result"
      ? "GOOGLE_DRIVE"
      : "HOME"
  ));
  const [knowledgeBase, setKnowledgeBase] = useState<CurrentKnowledgeBaseResponse | null>(null);
  const [knowledgeBaseError, setKnowledgeBaseError] = useState<string | null>(null);

  const refresh = useCallback(async (currentUser?: User | null): Promise<boolean> => {
    setRefreshing(true);
    setSystemError(null);

    if (!PUBLIC_DEMO_MODE) {
      try {
        const [healthResult, runtimeHealthResult, versionResult] = await Promise.all([
          readHealth(),
          apiGet<HealthResponse>("/api/v1/runtime/health"),
          apiGet<VersionResponse>("/api/v1/version"),
        ]);
        setHealth(healthResult);
        setRuntimeHealth(runtimeHealthResult);
        setVersion(versionResult);
      } catch (error) {
        // Never leave an old HEALTHY/version snapshot visible after the current
        // refresh failed. A stale green status is more misleading than no status.
        setHealth(null);
        setRuntimeHealth(null);
        setVersion(null);
        setSystemError(error instanceof Error ? error.message : "無法取得系統狀態");
      }
    }

    const activeUser = currentUser ?? (await userManager.getUser());
    if (!activeUser || activeUser.expired) {
      setMe(null);
      setTenant(null);
      setIdentityError(null);
      setBootstrapEligible(false);
      setEnrollmentEligible(false);
      setRefreshing(false);
      return false;
    }

    try {
      const [meResult, tenantResult] = await Promise.all([
        apiGet<CurrentUserResponse>("/api/v1/me", activeUser.access_token),
        apiGet<CurrentTenantResponse>("/api/v1/tenant", activeUser.access_token),
      ]);
      if (!meResult.roles.includes("TENANT_ADMIN")) clearPendingCustomerExport();
      readPendingManualUploadDelete(`${meResult.user_id}:${meResult.tenant_id}:${meResult.membership_id}`);
      setMe(meResult);
      setTenant(tenantResult);
      setIdentityError(null);
      setBootstrapEligible(false);
      setEnrollmentEligible(false);
      setEnrollmentError(null);
      return true;
    } catch (error) {
      setMe(null);
      setTenant(null);
      if (error instanceof APIError && error.status === 403) {
        const isBootstrapRequired = error.message === BOOTSTRAP_REQUIRED_DETAIL;
        const isUnlinkedIdentity = error.message === UNLINKED_IDENTITY_DETAIL;
        setBootstrapEligible(isBootstrapRequired);
        setEnrollmentEligible(isUnlinkedIdentity);
        setIdentityError(
          isBootstrapRequired
            ? "你已通過 Keycloak 驗證，但部署初始化尚未完成。部署程序會自動建立 Tenant 與首位管理員；完成後重新整理即可。"
            : error.message,
        );
      } else {
        setBootstrapEligible(false);
        setEnrollmentEligible(false);
        setIdentityError(error instanceof Error ? error.message : "無法取得 AI Box 身分資訊");
      }
      return false;
    } finally {
      setRefreshing(false);
    }
  }, []);

  const submitTenantAdminEnrollment = useCallback(async () => {
    if (!user || user.expired) {
      setEnrollmentError("Keycloak Session 已失效，請重新登入。");
      return;
    }
    const invitationId = enrollmentInvitationId.trim();
    const oneTimeClaimToken = enrollmentClaimToken;
    if (!invitationId || !oneTimeClaimToken) {
      setEnrollmentError("請填寫 Invitation ID 與 Claim Token。");
      return;
    }

    setEnrollmentClaimToken("");
    setEnrollmentSubmitting(true);
    setEnrollmentError(null);
    try {
      await claimTenantAdminEnrollment(
        {
          invitation_id: invitationId,
          claim_token: oneTimeClaimToken,
        },
        user.access_token,
      );
      const identityReady = await refresh(user);
      if (!identityReady) {
        setEnrollmentError("認領結果尚未確認，請重新整理身分狀態後再處理。");
      }
    } catch (error) {
      const recovered = await refresh(user);
      if (!recovered) {
        setEnrollmentError(
          error instanceof Error ? error.message : "Tenant Admin Enrollment 失敗",
        );
      }
    } finally {
      setEnrollmentSubmitting(false);
    }
  }, [enrollmentClaimToken, enrollmentInvitationId, refresh, user]);

  useEffect(() => {
    let active = true;
    let initialized = false;
    const unsubscribe = authRenewalController.subscribe((snapshot) => {
      if (!active) return;
      setAuthRenewalState(snapshot.state);
      setUser(snapshot.user);
      if (snapshot.state === "EXPIRED") {
        setMe(null);
        setTenant(null);
        setIdentityError(null);
        setBootstrapEligible(false);
        setEnrollmentEligible(false);
        setEnrollmentError(null);
      } else if (initialized && snapshot.state === "VALID" && snapshot.user) {
        void refresh(snapshot.user);
      }
    });

    void (async () => {
      try {
        const currentUser = await userManager.getUser();
        if (currentUser?.expired) {
          await authRenewalController.expire();
          await refresh(null);
        } else {
          authRenewalController.syncUser(currentUser);
          await refresh(currentUser);
        }
      } catch (error) {
        if (active) {
          setSystemError(error instanceof Error ? error.message : "登入流程失敗");
        }
      } finally {
        initialized = true;
        if (active) setLoading(false);
      }
    })();
    return () => {
      active = false;
      unsubscribe();
    };
  }, [refresh]);

  useEffect(() => {
    let active = true;
    if (
      !PUBLIC_DEMO_MODE
      || !me
      || !tenant
      || !user
      || user.expired
      || !user.access_token
    ) {
      setKnowledgeBase(null);
      setKnowledgeBaseError(null);
      return () => {
        active = false;
      };
    }

    void getCurrentKnowledgeBase(user.access_token)
      .then((result) => {
        if (!active) return;
        setKnowledgeBase(result);
        setKnowledgeBaseError(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setKnowledgeBase(null);
        setKnowledgeBaseError(
          error instanceof Error ? error.message : "無法取得目前企業知識庫",
        );
      });

    return () => {
      active = false;
    };
  }, [me, tenant, user]);

  if (loading) {
    return (
      <div className="centered-screen">
        <Spin size="large" tip="正在載入 AI Box…" />
      </div>
    );
  }

  if (PUBLIC_DEMO_MODE && me && tenant && user?.access_token) {
    const capabilities = visibleWorkspaceCapabilities({
      publicDemoMode: true,
      roles: me.roles,
    });
    const requestedView = window.location.pathname === "/google-drive/oauth/result"
      ? "GOOGLE_DRIVE"
      : publicView;
    const activeView = capabilities.some(({ id }) => id === requestedView)
      ? requestedView
      : "HOME";

    let workspaceContent;
    if (activeView === "KNOWLEDGE") {
      workspaceContent = (
        <div className="aibox-workspace-view-stack">
          <PageHeader
            title="企業知識庫"
            description="上傳企業文件、更新版本，並以 Product READY 與 Citation 驗證可用性。"
          />
          <ManualUploadDemoCard accessToken={user.access_token} identityScope={`${me.user_id}:${me.tenant_id}:${me.membership_id}`} />
          {me.membership_status === "ACTIVE" && tenant.status === "ACTIVE" && <ReminderCard key={`${me.user_id}:${me.tenant_id}:${me.membership_id}`} accessToken={user.access_token} />}
        </div>
      );
    } else if (activeView === "GOOGLE_DRIVE" && me.roles.includes("TENANT_ADMIN")) {
      workspaceContent = (
        <div className="aibox-workspace-view-stack">
          <PageHeader
            title="企業資料來源"
            description="管理目前 Tenant 已選定的 Google Drive 資料來源與同步狀態。"
          />
          <GoogleDriveSourceAdminCard accessToken={user.access_token} />
        </div>
      );
    } else if (activeView === "NAS_SMB" && me.roles.includes("TENANT_ADMIN")) {
      workspaceContent = (
        <div className="aibox-workspace-view-stack">
          <PageHeader
            title="NAS / SMB 資料來源"
            description="由 AI Box 管理目前 Tenant 的專用企業檔案來源與同步狀態。"
          />
          <NasSmbSourceAdminCard
            accessToken={user.access_token}
            knowledgeBase={knowledgeBase}
          />
        </div>
      );
    } else if (activeView === "SECURITY" && me.roles.includes("TENANT_ADMIN")) {
      workspaceContent = (
        <div className="aibox-workspace-view-stack">
          <PageHeader title="安全事件" description="只讀查看目前企業的權限拒絕紀錄，不包含文件或問題內容。" />
          <SecurityEventAdminCard key={`${me.user_id}:${me.tenant_id}:${me.membership_id}`} accessToken={user.access_token} />
        </div>
      );
    } else if (activeView === "DATA_EXPORT" && me.roles.includes("TENANT_ADMIN")) {
      workspaceContent = (
        <div className="aibox-workspace-view-stack">
          <PageHeader
            title="資料匯出"
            description="由目前 Tenant 的管理員產生客戶資料與使用證據檔案。"
          />
          <CustomerDataExportPanel
            accessToken={user.access_token}
            identityScope={`${me.user_id}:${me.tenant_id}:${me.membership_id}`}
          />
        </div>
      );
    } else {
      workspaceContent = (
        <HomeWorkspace
          userName={me.display_name}
          accessToken={user.access_token}
          knowledgeBase={knowledgeBase}
          capabilities={capabilities}
          onNavigate={setPublicView}
        />
      );
    }

    const publicNotice = (
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        {systemError && (
          <Alert type="error" showIcon message="工作空間讀取失敗" description={systemError} />
        )}
        {knowledgeBaseError && (
          <Alert type="error" showIcon message="知識庫不可用" description={knowledgeBaseError} />
        )}
        {authRenewalState === "RENEWING" && (
          <Alert type="info" showIcon message="正在延續登入狀態" />
        )}
        {authRenewalState === "RETRYING" && (
          <Alert type="warning" showIcon message="登入續期暫時失敗，正在重試" />
        )}
        {authRenewalState === "REAUTH_REQUIRED" && (
          <Alert
            type="warning"
            showIcon
            message="需要重新登入"
            description="目前登入在原到期時間前仍可使用。"
            action={<Button onClick={() => void beginLogin()}>重新登入</Button>}
          />
        )}
      </Space>
    );

    return (
      <ConfigProvider theme={aiBoxWorkspaceTheme}>
        <AppShell
          capabilities={capabilities}
          activeView={activeView}
          tenantName={tenant.name}
          userName={me.display_name}
          primaryRole={me.roles[0] ?? "MEMBER"}
          refreshing={refreshing}
          onNavigate={setPublicView}
          onRefresh={() => void refresh(user)}
          onLogout={() => void localLogout()}
          notice={publicNotice}
          contextPanel={(
            <WorkspaceContextPanel
              me={me}
              tenant={tenant}
              knowledgeBase={knowledgeBase}
              accountControl={<LineIdentityLinkCard accessToken={user.access_token} />}
            />
          )}
        >
          {workspaceContent}
        </AppShell>
      </ConfigProvider>
    );
  }

  return (
    <Layout className="app-layout">
      <Header className="app-header">
        <div>
          <Title level={3} className="header-title">
            AI Box
          </Title>
          <Text type="secondary">Sprint 0 · Identity / Runtime</Text>
        </div>
        <Space>
          <Button
            icon={<ReloadOutlined />}
            loading={refreshing}
            onClick={() => void refresh(user)}
          >
            重新整理
          </Button>
          {user ? (
            <Button onClick={() => void localLogout()}>登出本機 Session</Button>
          ) : (
            <Button type="primary" icon={<LoginOutlined />} onClick={() => void beginLogin()}>
              公司帳號登入
            </Button>
          )}
        </Space>
      </Header>

      <Content className="app-content">
        <Space direction="vertical" size="large" className="content-stack">
          {systemError && <Alert type="error" showIcon message="系統狀態讀取失敗" description={systemError} />}
          {identityError && <Alert type="warning" showIcon message="AI Box 身分尚未就緒" description={identityError} />}
          {authRenewalState === "RENEWING" && (
            <Alert type="info" showIcon message="正在延續登入狀態" />
          )}
          {authRenewalState === "RETRYING" && (
            <Alert type="warning" showIcon message="登入續期暫時失敗，正在重試" />
          )}
          {authRenewalState === "REAUTH_REQUIRED" && (
            <Alert
              type="warning"
              showIcon
              message="自動續期失敗"
              description="目前登入在原到期時間前仍可使用，請重新登入。"
              action={<Button onClick={() => void beginLogin()}>重新登入</Button>}
            />
          )}
          {authRenewalState === "EXPIRED" && (
            <Alert type="error" showIcon message="登入已到期，請重新登入" />
          )}

          {!user && (
            <Card>
              <Title level={4}>登入 AI Box</Title>
              <Paragraph>
                使用 Keycloak 完成公司帳號驗證。登入成功只代表身分已驗證；實際可用的 Tenant、Role 與 Knowledge 權限仍由 AI Box Membership / ACL 決定。
              </Paragraph>
              <Space wrap>
                <Button type="primary" icon={<LoginOutlined />} onClick={() => void beginLogin()}>
                  開始登入
                </Button>
                <Button onClick={() => void beginLogin({ forceReauthentication: true })}>
                  使用其他公司帳號登入
                </Button>
              </Space>
            </Card>
          )}

          {user && (
            <Card title="登入狀態">
              <Descriptions column={1} size="small">
                <Descriptions.Item label="Keycloak Subject">{user.profile.sub}</Descriptions.Item>
                <Descriptions.Item label="Username">
                  {String(user.profile.preferred_username ?? "-")}
                </Descriptions.Item>
                <Descriptions.Item label="Token 狀態">
                  <Tag>{authRenewalState}</Tag>
                </Descriptions.Item>
              </Descriptions>
            </Card>
          )}

          {user && bootstrapEligible && !me && (
            <Card title="部署初始化尚未完成">
              <Paragraph style={{ marginBottom: 0 }}>
                部署程序會自動建立 Tenant 與首位管理員，不需要在瀏覽器輸入部署密鑰。請稍後重新整理；若狀態持續不變，請檢查部署紀錄。
              </Paragraph>
            </Card>
          )}

          {!PUBLIC_DEMO_MODE && user && enrollmentEligible && !bootstrapEligible && !me && (
            <Card title="完成 Tenant Admin Enrollment">
              <Space direction="vertical" size="middle" style={{ width: "100%" }}>
                <Paragraph style={{ marginBottom: 0 }}>
                  你已通過 Keycloak 驗證，但尚未連結到 AI Box。請輸入 operator 交付的一次性邀請資料；Claim Token 只用於這次請求，不會寫入瀏覽器儲存空間。
                </Paragraph>
                {enrollmentError && (
                  <Alert
                    type="error"
                    showIcon
                    message="管理員認領失敗"
                    description={enrollmentError}
                  />
                )}
                <Input
                  aria-label="Invitation ID"
                  placeholder="Invitation ID"
                  value={enrollmentInvitationId}
                  autoComplete="off"
                  onChange={(event) => setEnrollmentInvitationId(event.target.value)}
                />
                <Input.Password
                  aria-label="Claim Token"
                  placeholder="Claim Token"
                  value={enrollmentClaimToken}
                  autoComplete="off"
                  onChange={(event) => setEnrollmentClaimToken(event.target.value)}
                />
                <Button
                  type="primary"
                  loading={enrollmentSubmitting}
                  disabled={!enrollmentInvitationId.trim() || !enrollmentClaimToken}
                  onClick={() => void submitTenantAdminEnrollment()}
                >
                  完成管理員認領
                </Button>
              </Space>
            </Card>
          )}

          {me && tenant && (
            <Card title="AI Box Identity Context">
              <Descriptions column={1} size="small">
                <Descriptions.Item label="使用者">{me.display_name}</Descriptions.Item>
                <Descriptions.Item label="user_id">{me.user_id}</Descriptions.Item>
                <Descriptions.Item label="Tenant">{tenant.name}</Descriptions.Item>
                <Descriptions.Item label="tenant_id">{tenant.tenant_id}</Descriptions.Item>
                <Descriptions.Item label="membership_id">{me.membership_id}</Descriptions.Item>
                <Descriptions.Item label="Role">
                  <Space wrap>{me.roles.map((role) => <Tag key={role}>{role}</Tag>)}</Space>
                </Descriptions.Item>
                <Descriptions.Item label="Identity Provider">{me.identity_provider}</Descriptions.Item>
                <Descriptions.Item label="Authentication Assurance">
                  {me.authentication_assurance}
                </Descriptions.Item>
              </Descriptions>
            </Card>
          )}

          {me && tenant && user?.access_token && (
            <ManualUploadDemoCard accessToken={user.access_token} identityScope={`${me.user_id}:${me.tenant_id}:${me.membership_id}`} />
          )}

          {me && tenant && user?.access_token && (
            <LineIdentityLinkCard accessToken={user.access_token} />
          )}

          {me?.membership_status === "ACTIVE" && tenant?.status === "ACTIVE" && user?.access_token && (
            <ReminderCard key={`${me.user_id}:${me.tenant_id}:${me.membership_id}`} accessToken={user.access_token} />
          )}

          {PUBLIC_DEMO_MODE && me?.roles.includes("TENANT_ADMIN") && user?.access_token && (
            <GoogleDriveSourceAdminCard accessToken={user.access_token} />
          )}

          {!PUBLIC_DEMO_MODE && me && me.roles.includes("TENANT_ADMIN") && user?.access_token && (
            <ModelProviderAdminCard accessToken={user.access_token} />
          )}

          {!PUBLIC_DEMO_MODE && (
            <>
              <Card title="AI Box Core Health">
                {health ? <HealthTags health={health} /> : <Text type="secondary">尚未取得 Health 資訊</Text>}
              </Card>

              <Card title="AI / Automation Runtime">
                {runtimeHealth ? (
                  <HealthTags health={runtimeHealth} />
                ) : (
                  <Text type="secondary">尚未取得 Runtime Health 資訊</Text>
                )}
              </Card>

              <Card title="Version">
                {version ? (
                  <Descriptions column={1} size="small">
                    <Descriptions.Item label="Application">{version.app_name}</Descriptions.Item>
                    <Descriptions.Item label="Version">{version.version}</Descriptions.Item>
                    <Descriptions.Item label="Environment">{version.environment}</Descriptions.Item>
                    <Descriptions.Item label="Deployment Mode">
                      {deploymentModeLabel(version.deployment_mode)}
                    </Descriptions.Item>
                  </Descriptions>
                ) : (
                  <Text type="secondary">尚未取得版本資訊</Text>
                )}
              </Card>
            </>
          )}
        </Space>
      </Content>
    </Layout>
  );
}
