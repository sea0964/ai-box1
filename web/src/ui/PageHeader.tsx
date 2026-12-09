import { Typography } from "antd";
import type { ReactNode } from "react";

const { Paragraph, Title } = Typography;

export default function PageHeader({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: ReactNode;
}) {
  return (
    <header className="aibox-workspace-page-header">
      <div>
        <Title level={1}>{title}</Title>
        <Paragraph>{description}</Paragraph>
      </div>
      {action && <div className="aibox-workspace-page-action">{action}</div>}
    </header>
  );
}
