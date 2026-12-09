import type { ConversationCitationResponse } from "./api";

export type CitationDisplayGroup = { citations: ConversationCitationResponse[] };

export function citationVersionLabel(citation: ConversationCitationResponse): string {
  const version = citation.display_snapshot.document_version_number;
  return typeof version === "number" && Number.isSafeInteger(version) && version > 0
    ? `文件版本 ${version}`
    : "版本未記錄";
}

// API snapshots are JSON values. Canonicalize objects without reordering arrays
// or mutating the evidence received from the server.
function canonicalValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalValue);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(Object.entries(value)
      .sort(([left], [right]) => left < right ? -1 : left > right ? 1 : 0)
      .map(([key, item]) => [key, canonicalValue(item)]));
  }
  return value;
}

export function groupCitationsForDisplay(
  citations: readonly ConversationCitationResponse[],
): CitationDisplayGroup[] {
  const groups = new Map<string, CitationDisplayGroup>();
  for (const citation of citations) {
    const identity = JSON.stringify(canonicalValue([
      citation.document_id, citation.document_version_id, citation.source_id,
      citation.locator, citation.display_snapshot, citation.source_snapshot,
    ]));
    const existing = groups.get(identity);
    if (existing) existing.citations.push(citation);
    else groups.set(identity, { citations: [citation] });
  }
  return [...groups.values()];
}
