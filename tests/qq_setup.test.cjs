"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { createCipheriv, randomBytes } = require("node:crypto");
const { bind } = require("../voice/bridge/qq_setup.cjs");

function completed(key, owner) {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", Buffer.from(key, "base64"), iv);
  const encrypted = Buffer.concat([iv, cipher.update("offline_only"), cipher.final(), cipher.getAuthTag()]);
  return { status: 2, bot_appid: 1001234, user_openid: owner, bot_encrypt_secret: encrypted.toString("base64") };
}

test("QQ onboarding only posts the key and the opaque task to the fixed origin", async t => {
  const calls = [];
  let key;
  t.mock.method(global, "fetch", async (url, options) => {
    assert.equal(options.redirect, "error");
    assert.equal(options.method, "POST");
    const body = JSON.parse(options.body);
    calls.push(url);
    if (calls.length === 1) {
      key = body.key;
      assert.equal(Buffer.from(key, "base64").length, 32);
      return Response.json({ retcode: 0, data: { task_id: "demo_ticket" } });
    }
    assert.deepEqual(body, { task_id: "demo_ticket" });
    return Response.json({ retcode: 0, data: completed(key, "qq_owner") });
  });
  const events = [];
  await bind(e => events.push(e), undefined, ms => assert.equal(ms, 2000));
  assert.deepEqual(calls, ["https://q.qq.com/lite/create_bind_task", "https://q.qq.com/lite/poll_bind_result"]);
  assert.deepEqual(events, [{ type: "qr", task_id: "demo_ticket" },
    { type: "bound", app_id: "1001234", open_id: "qq_owner", secret: "offline_only" }]);
});

test("pending, transient error, missing owner, expiry, authentication failure", async () => {
  const keys = new Set();
  for (const outcome of ["missing", "expired", "invalid", "tampered", "unavailable"]) {
    let key;
    let polls = 0;
    const events = [];
    const run = bind(e => events.push(e), async (method, body) => {
      if (method === "create_bind_task") {
        key = body.key;
        keys.add(key);
        return { task_id: "fixture" };
      }
      if (++polls === 1 || outcome === "unavailable") throw Error("offline");
      if (polls < 4) return { status: polls - 2 };
      if (outcome === "expired") return { status: 3 };
      if (outcome === "invalid") return { status: 10 };
      return completed(outcome === "tampered" ? randomBytes(32) : key);
    }, async () => {});
    if (outcome === "expired" || outcome === "missing") {
      await run;
      assert.equal(events[1].type, outcome === "expired" ? "expired" : "bound");
      if (outcome === "missing") assert.equal(events[1].open_id, "");
    } else {
      await assert.rejects(run);
      assert.equal(events.length, 1);
      if (outcome === "unavailable") assert.equal(polls, 3);
    }
  }
  assert.equal(keys.size, 5);
});
