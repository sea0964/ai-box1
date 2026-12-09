import type { ThemeConfig } from "antd";

export const aiBoxWorkspaceTheme: ThemeConfig = {
  token: {
    colorPrimary: "#2563eb",
    colorInfo: "#2563eb",
    colorSuccess: "#15966a",
    colorWarning: "#d97706",
    colorError: "#dc3347",
    colorBgLayout: "#f5f7fa",
    colorBgContainer: "#ffffff",
    colorText: "#172033",
    colorTextSecondary: "#667085",
    colorBorderSecondary: "#e5eaf2",
    borderRadius: 12,
    controlHeight: 40,
    fontFamily: '"Noto Sans TC", "PingFang TC", "Microsoft JhengHei", system-ui, sans-serif',
  },
  components: {
    Button: {
      borderRadius: 10,
      fontWeight: 600,
    },
    Card: {
      borderRadiusLG: 12,
    },
    Input: {
      borderRadius: 10,
    },
    Menu: {
      darkItemBg: "#172235",
      darkSubMenuItemBg: "#172235",
      darkItemSelectedBg: "#294c81",
      darkItemHoverBg: "#223652",
      itemBorderRadius: 9,
    },
  },
};
