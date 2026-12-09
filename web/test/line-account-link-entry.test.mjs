import assert from "node:assert/strict";
import test from "node:test";

import {
  CALLBACK_PATH,
  FLOW_MARKER,
  FLOW_PROTOCOL_STORAGE_KEY,
  FLOW_READBACK_STORAGE_KEY,
  FLOW_STORAGE_KEY,
  LINE_ACCOUNT_LINK_PATH,
  classifyCallbackState,
  coordinatePreReactEntry,
  clearV2CancellationReadback,
  hasV2CancellationReadback,
  isHandoffWireToken,
  markV2CancellationReadback,
  markV2RedirectReadback,
  readV2ReadbackMode,
  readFlowId,
  readFlowProtocolVersion,
  storeFlowId,
} from "../src/lineAccountLinkEntry.ts";

const AUTHORITY = "https://login.example.test/realms/aibox";
const ORIGIN = "https://box.example.test";
const VALID_FLOW_ID = "A1234567890_B123456789";
const VALID_HANDOFF = `lalh1.v1.${"A".repeat(16)}.${"A".repeat(22)}`;
const VALID_V2_HANDOFF = `lalh2.v1.${"A".repeat(16)}.${"A".repeat(22)}`;
const VALID_V3_DIRECT_HANDOFF = `lald3.v1.${"A".repeat(16)}.${"A".repeat(22)}`;

function locationFor(overrides = {}) {
  return {
    href: `${ORIGIN}/`,
    origin: ORIGIN,
    pathname: "/",
    search: "",
    hash: "",
    ...overrides,
  };
}

function historySpy() {
  const calls = [];
  return {
    calls,
    replaceState(...args) {
      calls.push(args);
    },
  };
}

test("captures an exact ALH1 fragment and scrubs it synchronously", () => {
  const history = historySpy();
  const result = coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_HANDOFF}`,
    }),
    history,
    oidcAuthority: AUTHORITY,
  });

  assert.deepEqual(history.calls, [[null, "", LINE_ACCOUNT_LINK_PATH]]);
  assert.deepEqual(result, {
    kind: "line-account-link",
    handoff: VALID_HANDOFF,
    invalidEntry: false,
  });
});

test("captures an exact lalh2 fragment without changing the request-local wire", () => {
  const history = historySpy();
  const result = coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_V2_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_V2_HANDOFF}`,
    }),
    history,
    oidcAuthority: AUTHORITY,
  });

  assert.deepEqual(history.calls, [[null, "", LINE_ACCOUNT_LINK_PATH]]);
  assert.deepEqual(result, {
    kind: "line-account-link",
    handoff: VALID_V2_HANDOFF,
    invalidEntry: false,
  });
});

test("V3 direct handoff enters AI Box login without retaining the secret in tab storage", () => {
  const history = historySpy();
  const result = coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_V3_DIRECT_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_V3_DIRECT_HANDOFF}`,
    }),
    history,
    oidcAuthority: AUTHORITY,
  });
  assert.deepEqual(history.calls, [[null, "", LINE_ACCOUNT_LINK_PATH]]);
  assert.deepEqual(result, {
    kind: "line-account-link",
    handoff: VALID_V3_DIRECT_HANDOFF,
    invalidEntry: false,
  });

  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  storeFlowId(storage, VALID_FLOW_ID);
  assert.equal(readFlowProtocolVersion(storage), "V3");
  assert.equal(values.get(FLOW_STORAGE_KEY), VALID_FLOW_ID);
  assert.equal([...values.values()].includes(VALID_V3_DIRECT_HANDOFF), false);
});

test("applies the reviewed V2 ciphertext bound without changing the V1 bound", () => {
  const nonce = Buffer.alloc(12).toString("base64url");
  const v1Maximum = Buffer.alloc(1_296).toString("base64url");
  const v2Maximum = Buffer.alloc(784).toString("base64url");
  const v2Oversized = Buffer.alloc(785).toString("base64url");

  assert.equal(isHandoffWireToken(`lalh1.v1.${nonce}.${v1Maximum}`), true);
  assert.equal(isHandoffWireToken(`lalh2.v1.${nonce}.${v2Maximum}`), true);
  assert.equal(isHandoffWireToken(`lalh2.v1.${nonce}.${v2Oversized}`), false);
  assert.equal(isHandoffWireToken(`lalh3.v1.${nonce}.${v2Maximum}`), false);
});

for (const rawHash of [
  "#handoff=",
  "#handoff=lalh1.v1.AAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBB&x=1",
  "#handoff=lalh1.v1.AAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBB+",
  "#handoff=lalh1.v1.AAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBB%2E",
  "#handoff=lalh1.v1.short.BBBBBBBBBBBBBBBBBBBBBB",
  "#handoff=lalb1.v1.AAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBB",
  `#handoff=${"A".repeat(2049)}`,
  "#other=lalh1.v1.AAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBB",
]) {
  test(`rejects and scrubs invalid raw fragment: ${rawHash.slice(0, 45)}`, () => {
    const history = historySpy();
    const result = coordinatePreReactEntry({
      location: locationFor({
        href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}${rawHash}`,
        pathname: LINE_ACCOUNT_LINK_PATH,
        hash: rawHash,
      }),
      history,
      oidcAuthority: AUTHORITY,
    });

    assert.deepEqual(history.calls, [[null, "", LINE_ACCOUNT_LINK_PATH]]);
    assert.deepEqual(result, {
      kind: "line-account-link",
      handoff: null,
      invalidEntry: true,
    });
  });
}

test("captures callback href once, scrubs before returning, and preserves bytes", () => {
  const callbackHref = `${ORIGIN}${CALLBACK_PATH}?code=abc&state=def&session_state=s1&iss=${encodeURIComponent(AUTHORITY)}`;
  let hrefReads = 0;
  const location = locationFor({
    origin: ORIGIN,
    pathname: CALLBACK_PATH,
    search: callbackHref.slice(callbackHref.indexOf("?")),
  });
  Object.defineProperty(location, "href", {
    get() {
      hrefReads += 1;
      return callbackHref;
    },
  });
  const history = historySpy();

  const result = coordinatePreReactEntry({ location, history, oidcAuthority: AUTHORITY });

  assert.equal(hrefReads, 1);
  assert.deepEqual(history.calls, [[null, "", CALLBACK_PATH]]);
  assert.deepEqual(result, { kind: "callback", callbackUrl: callbackHref });
});

test("rejects a callback whose browser origin differs from configured public origin", () => {
  const callbackHref = `${ORIGIN}${CALLBACK_PATH}?code=abc&state=def`;
  const history = historySpy();
  const result = coordinatePreReactEntry({
    location: locationFor({
      href: callbackHref,
      pathname: CALLBACK_PATH,
      search: "?code=abc&state=def",
    }),
    history,
    oidcAuthority: AUTHORITY,
    expectedOrigin: "https://canonical.example.test",
  });

  assert.deepEqual(history.calls, [[null, "", CALLBACK_PATH]]);
  assert.deepEqual(result, { kind: "callback", callbackUrl: null });
});

for (const query of [
  "?code=abc&state=def&state=again",
  "?code=abc&state=def&unknown=x",
  "?code=abc&error=denied&state=def",
  "?code=abc&state=def&iss=%E0%A4%A",
  `?code=abc&state=def&iss=${encodeURIComponent("https://other.example/realms/aibox")}`,
  "?error=access_denied",
  "?code=&state=def",
]) {
  test(`scrubs then rejects malformed callback query: ${query.slice(0, 55)}`, () => {
    const history = historySpy();
    const result = coordinatePreReactEntry({
      location: locationFor({
        href: `${ORIGIN}${CALLBACK_PATH}${query}`,
        pathname: CALLBACK_PATH,
        search: query,
      }),
      history,
      oidcAuthority: AUTHORITY,
    });

    assert.deepEqual(history.calls, [[null, "", CALLBACK_PATH]]);
    assert.deepEqual(result, { kind: "callback", callbackUrl: null });
  });
}

test("accepts only normal state or the fixed matching LINE marker", () => {
  assert.equal(classifyCallbackState(undefined, null), "normal");
  assert.equal(
    classifyCallbackState(
      { flow: FLOW_MARKER, flow_id: VALID_FLOW_ID },
      VALID_FLOW_ID,
    ),
    "line-account-link",
  );
  assert.equal(
    classifyCallbackState(
      { flow_id: VALID_FLOW_ID, flow: FLOW_MARKER, return_url: "/admin" },
      VALID_FLOW_ID,
    ),
    "invalid",
  );
  assert.equal(
    classifyCallbackState(
      { flow: FLOW_MARKER, flow_id: "B1234567890_B123456789" },
      VALID_FLOW_ID,
    ),
    "invalid",
  );
  assert.equal(classifyCallbackState(null, null), "invalid");
});

test("persists only a validated non-sensitive flow id", () => {
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };

  storeFlowId(storage, VALID_FLOW_ID);
  assert.deepEqual([...values], [[FLOW_STORAGE_KEY, VALID_FLOW_ID]]);
  assert.equal(readFlowId(storage), VALID_FLOW_ID);
  assert.throws(() => storeFlowId(storage, "capsule.secret"));
});

test("records only the captured V2 protocol marker beside its validated flow", () => {
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_V2_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_V2_HANDOFF}`,
    }),
    history: historySpy(),
    oidcAuthority: AUTHORITY,
  });

  storeFlowId(storage, VALID_FLOW_ID);

  assert.equal(values.get(FLOW_STORAGE_KEY), VALID_FLOW_ID);
  assert.equal(values.get(FLOW_PROTOCOL_STORAGE_KEY), "V2");
  assert.equal(readFlowProtocolVersion(storage), "V2");
  assert.equal([...values.values()].includes(VALID_V2_HANDOFF), false);
});

test("persists an exact flow-bound V2 cancellation readback marker without secrets", () => {
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_V2_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_V2_HANDOFF}`,
    }),
    history: historySpy(),
    oidcAuthority: AUTHORITY,
  });
  storeFlowId(storage, VALID_FLOW_ID);

  markV2CancellationReadback(storage, VALID_FLOW_ID);

  assert.equal(hasV2CancellationReadback(storage, VALID_FLOW_ID), true);
  assert.equal(values.get(FLOW_READBACK_STORAGE_KEY), `V2_CANCEL_READBACK:${VALID_FLOW_ID}`);
  assert.equal([...values.values()].some((value) => /token|nonce|subject|deadline/u.test(value)), false);
  clearV2CancellationReadback(storage, VALID_FLOW_ID);
  assert.equal(hasV2CancellationReadback(storage, VALID_FLOW_ID), false);
});

test("persists and verifies an exact flow-bound V2 redirect readback fence", () => {
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  coordinatePreReactEntry({
    location: locationFor({
      href: `${ORIGIN}${LINE_ACCOUNT_LINK_PATH}#handoff=${VALID_V2_HANDOFF}`,
      pathname: LINE_ACCOUNT_LINK_PATH,
      hash: `#handoff=${VALID_V2_HANDOFF}`,
    }),
    history: historySpy(),
    oidcAuthority: AUTHORITY,
  });
  storeFlowId(storage, VALID_FLOW_ID);

  markV2RedirectReadback(storage, VALID_FLOW_ID);

  assert.equal(readV2ReadbackMode(storage, VALID_FLOW_ID), "redirect");
  assert.equal(values.get(FLOW_READBACK_STORAGE_KEY), `V2_REDIRECT_READBACK:${VALID_FLOW_ID}`);
  assert.equal([...values.values()].some((value) => /token|nonce|subject|deadline/u.test(value)), false);
});

test("malformed or unreadable V2 readback state fails closed", () => {
  const values = new Map([
    [FLOW_STORAGE_KEY, VALID_FLOW_ID],
    [FLOW_PROTOCOL_STORAGE_KEY, "V2"],
    [FLOW_READBACK_STORAGE_KEY, "V2_REDIRECT_READBACK:wrong-flow"],
  ]);
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  assert.equal(readV2ReadbackMode(storage, VALID_FLOW_ID), "invalid");
  assert.equal(values.get(FLOW_READBACK_STORAGE_KEY), "V2_REDIRECT_READBACK:wrong-flow");

  assert.equal(readV2ReadbackMode({
    getItem: () => { throw new Error("blocked"); },
    setItem: () => {},
    removeItem: () => {},
  }, VALID_FLOW_ID), "invalid");
});

test("keeps malformed, stale-flow, and non-V2 readback markers fenced", () => {
  const values = new Map([[FLOW_STORAGE_KEY, VALID_FLOW_ID]]);
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };

  for (const marker of [
    "V2_CANCEL_READBACK:capsule.secret",
    "V2_CANCEL_READBACK:B1234567890_A123456789",
    JSON.stringify({ state: "V2_CANCEL_READBACK", flow_id: VALID_FLOW_ID, token: "secret" }),
  ]) {
    values.set(FLOW_READBACK_STORAGE_KEY, marker);
    assert.equal(hasV2CancellationReadback(storage, VALID_FLOW_ID), false);
    assert.equal(readV2ReadbackMode(storage, VALID_FLOW_ID), "invalid");
    assert.equal(values.get(FLOW_READBACK_STORAGE_KEY), marker);
  }

  assert.throws(() => markV2CancellationReadback(storage, VALID_FLOW_ID));
});
