import test from "node:test";
import assert from "node:assert/strict";
import { MANUAL_UPLOAD_SELECTION_KEY as key, readManualUploadSelection as read,
  saveManualUploadSelection as save, clearManualUploadSelection as clear } from "../src/manualUploadSelection.ts";
const id = n => `00000000-0000-0000-0000-${String(n).padStart(12, "0")}`;
const scope = `${id(4)}:${id(1)}:${id(5)}`;
const value = { operation: "manual-upload-selection", identityScope: scope,
  knowledgeBaseId: id(10), documentId: id(89), documentVersionId: id(90) };
const entries = new Map();
globalThis.window = { sessionStorage: { getItem: k => entries.get(k) ?? null,
  setItem: (k, v) => entries.set(k, v), removeItem: k => entries.delete(k) } };
test("selection round-trip stores exactly five fields and clears explicitly", () => {
  save(value); assert.deepEqual(read(scope), value);
  assert.equal(Object.keys(JSON.parse(entries.get(key))).length, 5);
  clear(); assert.equal(read(scope), null);
});
test("selection rejects a different identity scope", () => {
  save(value); assert.equal(read(`${id(6)}:${id(1)}:${id(7)}`), null);
  assert.equal(entries.has(key), false);
});
for (const patch of [{ documentId: "invalid" }, { identityScope: "invalid" }, { title: "private" }, { token: "secret" }]) {
  test(`selection rejects malformed or extra fields ${Object.keys(patch)[0]}`, () => {
    entries.set(key, JSON.stringify({ ...value, ...patch }));
    assert.equal(read(scope), null); assert.equal(entries.has(key), false);
  });
}
