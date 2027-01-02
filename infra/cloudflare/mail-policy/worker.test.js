import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { gzipSync } from "node:zlib";

import worker from "./worker.js";

const HOME = "https://mta-sts.pyracast.app";
const DETAIL = {
  "result-type": "certificate-expired",
  "receiving-mx-hostname": "alt1.aspmx.l.google.com",
  "failed-session-count": 1,
};
const entry = (domain = "pyracast.app", more = {}) => ({
  policy: { "policy-type": "sts", "policy-domain": domain },
  summary: { "total-successful-session-count": 7, "total-failure-session-count": 1 },
  "failure-details": [DETAIL],
  ...more,
});
const report = (policies = [entry()], more = {}) => ({
  "organization-name": "Example Mail",
  "report-id": "2027-01-01T00:00:00Z_pyracast.app",
  "date-range": { "end-datetime": "2027-01-01T23:59:59Z" },
  policies,
  ...more,
});

function store() {
  const kept = new Map();
  return [kept, { REPORTS: { put: async (key, ...rest) => kept.set(key, rest) } }];
}
async function post(body, env) {
  const request = new Request(`${HOME}/tls-reports`, { method: "POST", body });
  return (await worker.fetch(request, env)).status;
}

test("the policy is well formed and names five servers", () => {
  const file = readFileSync(new URL("public/.well-known/mta-sts.txt", import.meta.url), "utf8");
  const lines = file.trimEnd().split("\n");
  assert.equal(lines.shift(), "version: STSv1");
  assert.match(lines.shift(), /^mode: (testing|enforce|none)$/);
  assert.match(lines.pop(), /^max_age: \d{5,8}$/);
  assert.deepEqual(
    lines.toSorted(),
    ["alt1.", "alt2.", "alt3.", "alt4.", ""].map((name) => `mx: ${name}aspmx.l.google.com`),
  );
});

test("a repeated report is kept once, plain or compressed, a corrected one beside it", async () => {
  const [kept, env] = store();
  const body = JSON.stringify(report());
  for (const copy of [body, gzipSync(body)]) assert.equal(await post(copy, env), 200);
  assert.equal(kept.size, 1);
  const [[key, [value, options]]] = [...kept];
  assert.match(key, /^2027-01-01\/[0-9a-f]{16}$/);
  assert.equal(options.expirationTtl, 7776000);
  assert.deepEqual(JSON.parse(value).policies, [
    {
      type: "sts",
      sent: 7,
      failed: 1,
      failures: [{ reason: "certificate-expired", server: "alt1.aspmx.l.google.com", sessions: 1 }],
    },
  ]);
  assert.equal(await post(JSON.stringify(report([entry(), entry()])), env), 200);
  assert.equal(kept.size, 2);
});

test("a count that a report leaves out stays unknown", async () => {
  const [kept, env] = store();
  const bare = entry(undefined, { summary: undefined, "failure-details": undefined });
  assert.equal(await post(JSON.stringify(report([bare])), env), 200);
  const [[value]] = [...kept.values()];
  assert.deepEqual(JSON.parse(value).policies, [
    { type: "sts", sent: null, failed: null, failures: [] },
  ]);
});

test("anything else is refused and not kept", async () => {
  const [kept, env] = store();
  for (const [status, body] of [
    [400, undefined],
    [400, "no report"],
    [400, "null"],
    [400, JSON.stringify(report([entry("example.com")]))],
    [400, JSON.stringify(report(undefined, { "date-range": {} }))],
    [400, gzipSync("{}").subarray(0, 12)],
    [413, "x".repeat(256 * 1024 + 1)],
    [413, gzipSync(" ".repeat(1024 * 1024 + 1))],
  ]) {
    assert.equal(await post(body, env), status);
  }
  for (const [path, method] of [
    ["/", "GET"],
    ["/tls-reports", "GET"],
    ["/", "POST"],
  ]) {
    assert.equal((await worker.fetch(new Request(HOME + path, { method }), env)).status, 404);
  }
  assert.equal(kept.size, 0);
});

test("a store that fails is no fault of the sender", async () => {
  const env = { REPORTS: { put: () => Promise.reject(new TypeError("down")) } };
  await assert.rejects(post(JSON.stringify(report()), env), /down/);
});
