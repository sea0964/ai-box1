import assert from "node:assert/strict";
import test from "node:test";

import {
  PUBLIC_WORKSPACE_CAPABILITIES,
  visibleWorkspaceCapabilities,
} from "../src/capabilities.ts";

test("member sees only truthful home and knowledge navigation", () => {
  const capabilities = visibleWorkspaceCapabilities({
    publicDemoMode: true,
    roles: ["MEMBER"],
  });

  assert.deepEqual(capabilities.map(({ id }) => id), ["HOME", "KNOWLEDGE"]);
});

test("tenant admin additionally sees the real connector workspaces", () => {
  const capabilities = visibleWorkspaceCapabilities({
    publicDemoMode: true,
    roles: ["TENANT_ADMIN"],
  });

  assert.deepEqual(
    capabilities.map(({ id }) => id),
    ["HOME", "KNOWLEDGE", "GOOGLE_DRIVE", "NAS_SMB", "DATA_EXPORT", "SECURITY"],
  );
});

test("registry contains no future, disabled, or placeholder capability", () => {
  assert.deepEqual(
    PUBLIC_WORKSPACE_CAPABILITIES.map(({ id }) => id),
    ["HOME", "KNOWLEDGE", "GOOGLE_DRIVE", "NAS_SMB", "DATA_EXPORT", "SECURITY"],
  );

  const serialized = JSON.stringify(PUBLIC_WORKSPACE_CAPABILITIES);
  for (const forbidden of [
    "LINE",
    "SCHEDULER",
    "REMINDER",
    "SYSTEM_STATUS",
    "RECENT_CONVERSATIONS",
    "MARKETPLACE",
    "COMING_SOON",
    "DISABLED",
  ]) {
    assert.equal(serialized.includes(forbidden), false, forbidden);
  }
});

test("public workspace registry is never used outside the public demo bundle", () => {
  assert.deepEqual(
    visibleWorkspaceCapabilities({
      publicDemoMode: false,
      roles: ["TENANT_ADMIN"],
    }),
    [],
  );
});
