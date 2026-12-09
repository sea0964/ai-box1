import { SendOutlined } from "@ant-design/icons";
import { Alert, Button, Card, Input, Space, Typography } from "antd";
import { useState } from "react";

import {
  queryKnowledgeBase,
  type ConversationCitationResponse,
  type ConversationQueryResponse,
  type CurrentKnowledgeBaseResponse,
} from "./api";
import { formatEvidenceLocator } from "./ManualUploadDemoCard";
import { citationVersionLabel, groupCitationsForDisplay } from "./citationDisplay";
import StatusBadge from "./ui/StatusBadge";

const { Paragraph, Text } = Typography;

function citationTitle(citation: ConversationCitationResponse): string {
  for (const key of ["document_title", "title", "original_filename"]) {
    const value = citation.display_snapshot[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return `文件引用 ${citation.ordinal}`;
}

export default function KnowledgePromptComposer({
  accessToken,
  knowledgeBase,
}: {
  accessToken: string;
  knowledgeBase: CurrentKnowledgeBaseResponse | null;
}) {
  const [question, setQuestion] = useState("");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [answer, setAnswer] = useState<ConversationQueryResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);

  async function ask() {
    if (!knowledgeBase || !question.trim() || asking) return;
    setAsking(true);
    setError(null);
    try {
      const result = await queryKnowledgeBase(
        knowledgeBase.knowledge_base_id,
        question.trim(),
        conversationId,
        accessToken,
      );
      setAnswer(result);
      setConversationId(result.conversation_id);
      setQuestion("");
    } catch (cause) {
      setAnswer(null);
      setError(cause instanceof Error ? cause.message : "AI Box 暫時無法完成這次問答");
    } finally {
      setAsking(false);
    }
  }

  return (
    <div className="aibox-workspace-composer">
      <div className="aibox-workspace-composer-input">
        <Input.TextArea
          aria-label="向企業知識提問"
          placeholder="輸入問題，AI Box 會從你有權限的企業資料尋找答案…"
          value={question}
          maxLength={250}
          autoSize={{ minRows: 2, maxRows: 5 }}
          onChange={(event) => setQuestion(event.target.value)}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              void ask();
            }
          }}
        />
        <Button
          type="primary"
          size="large"
          icon={<SendOutlined />}
          disabled={!knowledgeBase || !question.trim()}
          loading={asking}
          onClick={() => void ask()}
        >
          詢問 AI Box
        </Button>
      </div>

      {error && <Alert type="error" showIcon message="問答未完成" description={error} />}
      {answer && (
        <Card className="aibox-workspace-answer" bordered={false}>
          <Space size={8} wrap>
            <Text strong>AI Box</Text>
            <StatusBadge status={answer.answer_status} />
          </Space>
          <Paragraph>{answer.content}</Paragraph>
          {answer.citations.length > 0 && (
            <div className="aibox-workspace-citations" aria-label="引用來源">
              {groupCitationsForDisplay(answer.citations).map(({ citations }) => (
                <span key={citations[0].citation_id}>
                  {citations.map((citation) => `[E${citation.ordinal}]`).join("、")} · {citationTitle(citations[0])} · {citationVersionLabel(citations[0])} · {formatEvidenceLocator(citations[0].locator)}
                </span>
              ))}
            </div>
          )}
        </Card>
      )}
    </div>
  );
}
