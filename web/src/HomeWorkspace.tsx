import { ArrowRightOutlined, CloudOutlined, DatabaseOutlined } from "@ant-design/icons";
import { Card, Typography } from "antd";

import type { CurrentKnowledgeBaseResponse } from "./api";
import type { WorkspaceCapability, WorkspaceViewId } from "./capabilities";
import KnowledgePromptComposer from "./KnowledgePromptComposer";

const { Paragraph, Text, Title } = Typography;

function shortcutIcon(capability: WorkspaceCapability) {
  if (capability.icon === "google-drive") return <CloudOutlined />;
  return <DatabaseOutlined />;
}

export default function HomeWorkspace({
  userName,
  accessToken,
  knowledgeBase,
  capabilities,
  onNavigate,
}: {
  userName: string;
  accessToken: string;
  knowledgeBase: CurrentKnowledgeBaseResponse | null;
  capabilities: readonly WorkspaceCapability[];
  onNavigate: (view: WorkspaceViewId) => void;
}) {
  const shortcuts = capabilities.filter((capability) => capability.showInShortcut);
  return (
    <div className="aibox-workspace-home">
      <section className="aibox-workspace-welcome" aria-labelledby="workspace-welcome-title">
        <Text className="aibox-workspace-eyebrow">ENTERPRISE KNOWLEDGE</Text>
        <Title id="workspace-welcome-title" level={1}>你好，{userName}</Title>
        <Paragraph>讓 AI 幫你查找資料、處理文件與完成工作。</Paragraph>
        <KnowledgePromptComposer accessToken={accessToken} knowledgeBase={knowledgeBase} />
      </section>

      {shortcuts.length > 0 && (
        <section aria-labelledby="workspace-shortcuts-title">
          <div className="aibox-workspace-section-heading">
            <Title id="workspace-shortcuts-title" level={2}>快捷功能</Title>
            <Text type="secondary">只顯示目前可正常使用的能力</Text>
          </div>
          <div className="aibox-workspace-shortcuts">
            {shortcuts.map((capability) => (
              <Card
                key={capability.id}
                className="aibox-workspace-shortcut"
                hoverable
              >
                <button type="button" onClick={() => onNavigate(capability.id)}>
                  <span className="aibox-workspace-shortcut-icon">{shortcutIcon(capability)}</span>
                  <span>
                    <Text strong>{capability.label}</Text>
                    <Text type="secondary">{capability.description}</Text>
                  </span>
                  <ArrowRightOutlined aria-hidden="true" />
                </button>
              </Card>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
