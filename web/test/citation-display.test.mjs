import assert from "node:assert/strict";
import test from "node:test";
import * as citationDisplay from "../src/citationDisplay.ts";

const { groupCitationsForDisplay } = citationDisplay;

const citation = (overrides = {}) => ({
  citation_id: "one", ordinal: 1, document_id: "doc", document_version_id: "v1",
  source_id: null, locator: { kind: "pptx", slide: 2 },
  display_snapshot: { document_title: "設備" }, source_snapshot: { type: "UPLOAD" },
  ...overrides,
});

test("groups locations while preserving every object, ordinal and first-seen order", () => {
  const input = [citation({ ordinal: 8 }), citation({ citation_id: "two", locator: { kind: "pptx", slide: 3 } }),
    citation({ citation_id: "three", ordinal: 2 }), citation({ citation_id: "four", document_version_id: "v2" })];
  const groups = groupCitationsForDisplay(input);
  assert.deepEqual(groups.map(g => g.citations.map(c => c.ordinal)), [[8, 2], [1], [1]]);
  assert.equal(groups[0].citations[0], input[0]);
  assert.equal(groups[0].citations[1], input[2]);
});

for (const [field, value] of Object.entries({
  document_id: "other", document_version_id: "v2", source_id: "external",
  locator: { kind: "pptx", slide: 2, extra: "distinct" },
  display_snapshot: { document_title: "其他" }, source_snapshot: { type: "DRIVE" },
})) {
  test(`does not merge differing ${field}`, () => {
    assert.equal(groupCitationsForDisplay([citation(), citation({ [field]: value })]).length, 2);
  });
}

test("object key order is insignificant at every depth and input is untouched", () => {
  const left = citation({ locator: { kind: "pptx", nested: { a: 1, b: [2, 3] } } });
  const right = citation({ locator: { nested: { b: [2, 3], a: 1 }, kind: "pptx" } });
  const input = [left, right];
  const before = structuredClone(input);
  const freeze = value => { if (value && typeof value === "object") { Object.values(value).forEach(freeze); Object.freeze(value); } };
  freeze(input);
  assert.equal(groupCitationsForDisplay(input).length, 1);
  assert.deepEqual(input, before);
});

test("array order and missing versus null fields remain distinct", () => {
  const input = [citation({ locator: { path: [1, 2] } }), citation({ locator: { path: [2, 1] } }),
    citation({ locator: {} }), citation({ locator: { path: null } })];
  assert.equal(groupCitationsForDisplay(input).length, 4);
});

test("empty input has no groups", () => {
  assert.deepEqual(groupCitationsForDisplay([]), []);
});

test("uses immutable product version snapshot for a citation label", () => {
  assert.equal(citationDisplay.citationVersionLabel?.(citation({ display_snapshot: {
    document_title: "保固手冊.pdf", document_version_number: 2,
  } })), "文件版本 2");
});

test("does not invent a version for legacy citations without a snapshot", () => {
  assert.equal(citationDisplay.citationVersionLabel?.(citation()), "版本未記錄");
  assert.equal(citationDisplay.citationVersionLabel?.(citation({ display_snapshot: {
    document_title: "保固手冊.pdf", document_version_number: "2",
  } })), "版本未記錄");
});
