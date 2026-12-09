import { Tag } from "antd";

function statusColor(status: string): string {
  if (["ACTIVE", "READY", "VALID", "ANSWERED", "HEALTHY"].includes(status)) return "success";
  if (["FAILED", "DENIED", "EXPIRED", "REAUTH_REQUIRED"].includes(status)) return "error";
  if (["PROCESSING", "RENEWING", "RETRYING"].includes(status)) return "processing";
  return "blue";
}

export default function StatusBadge({ status }: { status: string }) {
  return <Tag color={statusColor(status)}>{status}</Tag>;
}
