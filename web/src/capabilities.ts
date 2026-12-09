export type WorkspaceViewId = "HOME" | "KNOWLEDGE" | "GOOGLE_DRIVE" | "NAS_SMB" | "DATA_EXPORT" | "SECURITY";

export type WorkspaceCapability = {
  id: WorkspaceViewId;
  label: string;
  description: string;
  icon: "home" | "knowledge" | "google-drive";
  showInNavigation: true;
  showInShortcut: boolean;
  requiredRoles?: readonly string[];
};

export const PUBLIC_WORKSPACE_CAPABILITIES: readonly WorkspaceCapability[] = [
  {
    id: "HOME",
    label: "首頁",
    description: "從企業知識開始提問",
    icon: "home",
    showInNavigation: true,
    showInShortcut: false,
  },
  {
    id: "KNOWLEDGE",
    label: "知識庫",
    description: "上傳、更新與驗證企業文件",
    icon: "knowledge",
    showInNavigation: true,
    showInShortcut: true,
  },
  {
    id: "GOOGLE_DRIVE",
    label: "Google Drive",
    description: "管理已選定的企業資料來源",
    icon: "google-drive",
    showInNavigation: true,
    showInShortcut: true,
    requiredRoles: ["TENANT_ADMIN"],
  },
  {
    id: "NAS_SMB",
    label: "NAS / SMB",
    description: "管理企業內部檔案來源與同步狀態",
    icon: "knowledge",
    showInNavigation: true,
    showInShortcut: true,
    requiredRoles: ["TENANT_ADMIN"],
  },
  {
    id: "DATA_EXPORT",
    label: "資料匯出",
    description: "產生客戶資料與使用證據",
    icon: "knowledge",
    showInNavigation: true,
    showInShortcut: false,
    requiredRoles: ["TENANT_ADMIN"],
  },
  {
    id: "SECURITY",
    label: "安全事件",
    description: "查看目前企業的權限拒絕紀錄",
    icon: "knowledge",
    showInNavigation: true,
    showInShortcut: false,
    requiredRoles: ["TENANT_ADMIN"],
  },
];

export function visibleWorkspaceCapabilities({
  publicDemoMode,
  roles,
}: {
  publicDemoMode: boolean;
  roles: readonly string[];
}): readonly WorkspaceCapability[] {
  if (!publicDemoMode) return [];
  const roleSet = new Set(roles);
  return PUBLIC_WORKSPACE_CAPABILITIES.filter((capability) => (
    capability.requiredRoles === undefined
    || capability.requiredRoles.every((role) => roleSet.has(role))
  ));
}
