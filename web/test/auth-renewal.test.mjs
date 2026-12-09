import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  createAuthRenewalController,
  MAX_RENEW_ATTEMPTS,
  RENEW_RETRY_DELAY_MS,
  SILENT_REQUEST_TIMEOUT_SECONDS,
} from "../src/authRenewal.ts";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function fakeScheduler() {
  let nextId = 1;
  const tasks = new Map();
  return {
    setTimeout(callback, delayMilliseconds) {
      const id = nextId;
      nextId += 1;
      tasks.set(id, { callback, delayMilliseconds });
      return id;
    },
    clearTimeout(id) {
      tasks.delete(id);
    },
    pending() {
      return [...tasks.values()].map(({ delayMilliseconds }) => delayMilliseconds);
    },
    async runNext() {
      const first = tasks.entries().next();
      assert.equal(first.done, false, "expected a scheduled retry");
      const [id, task] = first.value;
      tasks.delete(id);
      task.callback();
      await Promise.resolve();
      await Promise.resolve();
    },
  };
}

function user(expiresAt = 2_000_000_000, accessToken = "access-a") {
  return {
    access_token: accessToken,
    refresh_token: `refresh-for-${accessToken}`,
    expires_at: expiresAt,
    expired: false,
    profile: { sub: "user-1" },
  };
}

function fakeManager(initialUser = user()) {
  const expiringHandlers = new Set();
  const expiredHandlers = new Set();
  const signinSilentCalls = [];
  let currentUser = initialUser;
  let removeUserCalls = 0;
  let signinSilentImpl = async () => user(2_000_000_300, "access-b");

  return {
    manager: {
      events: {
        addAccessTokenExpiring(handler) {
          expiringHandlers.add(handler);
          return () => expiringHandlers.delete(handler);
        },
        addAccessTokenExpired(handler) {
          expiredHandlers.add(handler);
          return () => expiredHandlers.delete(handler);
        },
      },
      async getUser() {
        return currentUser;
      },
      async signinSilent(options) {
        signinSilentCalls.push(options);
        const result = await signinSilentImpl();
        currentUser = result;
        return result;
      },
      async removeUser() {
        removeUserCalls += 1;
        currentUser = null;
      },
    },
    emitExpiring() {
      for (const handler of [...expiringHandlers]) void handler();
    },
    emitExpired() {
      for (const handler of [...expiredHandlers]) void handler();
    },
    setSigninSilentImpl(implementation) {
      signinSilentImpl = implementation;
    },
    setCurrentUser(value) {
      currentUser = value;
    },
    counts() {
      return {
        expiringHandlers: expiringHandlers.size,
        expiredHandlers: expiredHandlers.size,
        signinSilentCalls: signinSilentCalls.length,
        removeUserCalls,
      };
    },
    signinSilentCalls,
  };
}

test("OIDC config keeps library auto-renew disabled and forbids offline or iframe flow", async () => {
  const source = await readFile(new URL("../src/auth.ts", import.meta.url), "utf8");

  assert.match(source, /automaticSilentRenew:\s*false/u);
  assert.match(source, /accessTokenExpiringNotificationTimeInSeconds:\s*60/u);
  assert.match(source, /silentRequestTimeoutInSeconds:\s*10/u);
  assert.match(source, /scope:\s*"openid profile email"/u);
  assert.doesNotMatch(source, /offline_access/u);
  assert.doesNotMatch(source, /silent_redirect_uri/u);
  assert.doesNotMatch(source, /startSilentRenew/u);
  assert.doesNotMatch(source, /client_secret/u);
  const logoutBody = source.slice(source.indexOf("export async function localLogout"));
  assert.ok(
    logoutBody.indexOf("authRenewalController.syncUser(null)")
      < logoutBody.indexOf("await userManager.removeUser()"),
    "logout must invalidate the renewal generation before removing persisted OIDC state",
  );
});

async function settle() {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

test("LINE explicit account switch invalidates renewal before reauthentication", async () => {
  const source = await readFile(new URL("../src/auth.ts", import.meta.url), "utf8");
  const body = source.slice(source.indexOf("export async function beginLineAccountLinkLogin"), source.indexOf("export async function completeLogin"));
  assert.match(body, /forceReauthentication = false/u);
  assert.match(body, /if \(forceReauthentication\)\s*\{\s*authRenewalController.syncUser\(null\);\s*await userManager.removeUser\(\);/u);
  assert.match(body, /forceReauthentication \? \{ prompt: "login" \} : \{\}/u);
  assert.ok(body.indexOf("readFlowId") < body.indexOf("syncUser(null)"));
  assert.ok(body.indexOf("await userManager.removeUser()") < body.indexOf("await userManager.signinRedirect("));
  // Plain login must not force a prompt; only explicit reauthentication (PM79) may request prompt=login.
  const plainLogin = source.slice(source.indexOf("export async function beginLogin"), source.indexOf("export async function beginLineAccountLinkLogin"));
  assert.match(plainLogin, /forceReauthentication = false/u);
  assert.match(plainLogin, /forceReauthentication \? \{ prompt: "login" \} : undefined/u);
  const page = await readFile(new URL("../src/LineAccountLinkPage.tsx", import.meta.url), "utf8");
  assert.match(page, /beginLineAccountLinkLogin\(flowId,\s*\{\s*forceReauthentication: replaceIdentity,/u);
});

test("controller start is idempotent and one expiry performs one pinned-library refresh", async () => {
  const fake = fakeManager();
  const scheduler = fakeScheduler();
  const controller = createAuthRenewalController(fake.manager, { scheduler });

  controller.start();
  controller.start();
  controller.syncUser(user());
  fake.emitExpiring();
  await settle();

  assert.deepEqual(fake.counts(), {
    expiringHandlers: 1,
    expiredHandlers: 1,
    signinSilentCalls: 1,
    removeUserCalls: 0,
  });
  assert.deepEqual(fake.signinSilentCalls, [{
    silentRequestTimeoutInSeconds: SILENT_REQUEST_TIMEOUT_SECONDS,
  }]);
  assert.equal(controller.getSnapshot().state, "VALID");
  assert.equal(controller.getSnapshot().user.access_token, "access-b");
  assert.equal(MAX_RENEW_ATTEMPTS, 2);
});

test("duplicate expiry while renewal is pending never creates a duplicate request", async () => {
  const fake = fakeManager();
  const pending = deferred();
  fake.setSigninSilentImpl(() => pending.promise);
  const controller = createAuthRenewalController(fake.manager, {
    scheduler: fakeScheduler(),
  });
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  fake.emitExpiring();
  await settle();

  assert.equal(fake.counts().signinSilentCalls, 1);
  assert.equal(controller.getSnapshot().state, "RENEWING");

  pending.resolve(user(2_000_000_300, "access-b"));
  await settle();
  assert.equal(controller.getSnapshot().state, "VALID");
});

for (const failureName of ["http error", "timeout"]) {
  test(`a first ${failureName} gets one bounded retry and then succeeds`, async () => {
    const fake = fakeManager();
    const scheduler = fakeScheduler();
    let attempt = 0;
    fake.setSigninSilentImpl(async () => {
      attempt += 1;
      if (attempt === 1) {
        const error = new Error(failureName);
        error.name = failureName === "timeout" ? "ErrorTimeout" : "Error";
        throw error;
      }
      return user(2_000_000_300, "access-b");
    });
    const controller = createAuthRenewalController(fake.manager, { scheduler });
    controller.start();
    controller.syncUser(user());

    fake.emitExpiring();
    await settle();

    assert.equal(controller.getSnapshot().state, "RETRYING");
    assert.deepEqual(scheduler.pending(), [RENEW_RETRY_DELAY_MS]);
    await scheduler.runNext();
    await settle();

    assert.equal(fake.counts().signinSilentCalls, 2);
    assert.equal(controller.getSnapshot().state, "VALID");
    assert.deepEqual(scheduler.pending(), []);
  });
}

for (const failureName of ["http error", "timeout"]) {
  test(`two ${failureName} failures stop at REAUTH_REQUIRED without a third attempt`, async () => {
    const fake = fakeManager();
    const scheduler = fakeScheduler();
    fake.setSigninSilentImpl(async () => {
      const error = new Error(failureName);
      error.name = failureName === "timeout" ? "ErrorTimeout" : "Error";
      throw error;
    });
    const controller = createAuthRenewalController(fake.manager, { scheduler });
    controller.start();
    controller.syncUser(user());

    fake.emitExpiring();
    await settle();
    await scheduler.runNext();
    await settle();
    fake.emitExpiring();
    await settle();

    assert.equal(fake.counts().signinSilentCalls, 2);
    assert.equal(controller.getSnapshot().state, "REAUTH_REQUIRED");
    assert.deepEqual(scheduler.pending(), []);
  });
}

test("missing refresh token fails closed without iframe fallback", async () => {
  const fake = fakeManager({ ...user(), refresh_token: undefined });
  const controller = createAuthRenewalController(fake.manager, {
    scheduler: fakeScheduler(),
  });
  controller.start();
  controller.syncUser({ ...user(), refresh_token: undefined });

  fake.emitExpiring();
  await settle();

  assert.equal(fake.counts().signinSilentCalls, 0);
  assert.equal(controller.getSnapshot().state, "REAUTH_REQUIRED");
});

test("expiry during backoff cancels the retry and removes the local user", async () => {
  const fake = fakeManager();
  const scheduler = fakeScheduler();
  fake.setSigninSilentImpl(async () => {
    throw new Error("temporary failure");
  });
  const controller = createAuthRenewalController(fake.manager, { scheduler });
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  await settle();
  assert.equal(controller.getSnapshot().state, "RETRYING");
  fake.emitExpired();
  await settle();

  assert.equal(controller.getSnapshot().state, "EXPIRED");
  assert.deepEqual(scheduler.pending(), []);
  assert.equal(fake.counts().removeUserCalls, 1);
  assert.equal(fake.counts().signinSilentCalls, 1);
});

test("a late renewal success after expiry cannot resurrect the session", async () => {
  const fake = fakeManager();
  const pending = deferred();
  fake.setSigninSilentImpl(() => pending.promise);
  const controller = createAuthRenewalController(fake.manager, {
    scheduler: fakeScheduler(),
  });
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  await settle();
  fake.emitExpired();
  await settle();
  pending.resolve(user(2_000_000_300, "late-access"));
  await settle();

  assert.equal(controller.getSnapshot().state, "EXPIRED");
  assert.equal(controller.getSnapshot().user, null);
  assert.equal(fake.counts().removeUserCalls, 2);
});

test("logout while renewal is in flight fences a late success and removes its persisted user", async () => {
  const fake = fakeManager();
  const pending = deferred();
  const states = [];
  fake.setSigninSilentImpl(() => pending.promise);
  const controller = createAuthRenewalController(fake.manager, {
    scheduler: fakeScheduler(),
  });
  controller.subscribe(({ state }) => states.push(state));
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  await settle();
  controller.syncUser(null);
  const logoutStateIndex = states.length - 1;
  pending.resolve(user(2_000_000_300, "late-after-logout"));
  await settle();

  assert.equal(controller.getSnapshot().state, "IDLE");
  assert.equal(controller.getSnapshot().user, null);
  assert.equal(fake.counts().removeUserCalls, 1);
  assert.doesNotMatch(states.slice(logoutStateIndex + 1).join(","), /VALID/u);
});

test("logout during retry backoff cancels the retry and keeps the controller idle", async () => {
  const fake = fakeManager();
  const scheduler = fakeScheduler();
  fake.setSigninSilentImpl(async () => {
    throw new Error("temporary failure");
  });
  const controller = createAuthRenewalController(fake.manager, { scheduler });
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  await settle();
  assert.equal(controller.getSnapshot().state, "RETRYING");
  controller.syncUser(null);
  await settle();

  assert.equal(controller.getSnapshot().state, "IDLE");
  assert.deepEqual(scheduler.pending(), []);
  assert.equal(fake.counts().signinSilentCalls, 1);
});

test("a terminal cycle stays fenced until a user with a new expiry is synced", async () => {
  const fake = fakeManager();
  const scheduler = fakeScheduler();
  fake.setSigninSilentImpl(async () => {
    throw new Error("temporary failure");
  });
  const controller = createAuthRenewalController(fake.manager, { scheduler });
  controller.start();
  controller.syncUser(user());

  fake.emitExpiring();
  await settle();
  await scheduler.runNext();
  await settle();
  fake.emitExpiring();
  await settle();
  assert.equal(fake.counts().signinSilentCalls, 2);

  const renewedLogin = user(2_000_000_600, "fresh-login");
  fake.setCurrentUser(renewedLogin);
  fake.setSigninSilentImpl(async () => user(2_000_000_900, "access-c"));
  controller.syncUser(renewedLogin);
  fake.emitExpiring();
  await settle();

  assert.equal(fake.counts().signinSilentCalls, 3);
  assert.equal(controller.getSnapshot().state, "VALID");
});
