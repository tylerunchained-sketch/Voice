"use strict";

// QQ Bot onboarding protocol, documented by tencent-connect/qqbot-agent-sdk.
// Runs in the panel's private job. No user-login cookies, redirects or console UI.
const { randomBytes, webcrypto } = require("node:crypto");
const { setTimeout: delay } = require("node:timers/promises");

async function post(method, body) {
  const response = await fetch("https://q.qq.com/lite/" + method, {
    method: "POST", redirect: "error", signal: AbortSignal.timeout(10000),
    headers: { "Content-Type": "application/json", "Accept": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw Error();
  const result = await response.json();
  if (result?.retcode !== 0 || !result.data) throw Error();
  return result.data;
}

async function bind(emit, request = post, wait = delay) {
  const key = randomBytes(32);
  try {
    const { task_id } = await request("create_bind_task", { key: key.toString("base64") });
    if (typeof task_id !== "string" || !/^[!-~]{1,1024}$/.test(task_id)) throw Error();
    emit({ type: "qr", task_id });
    let failures = 0;
    for (;;) {
      await wait(2000);
      let reply;
      try {
        reply = await request("poll_bind_result", { task_id });
        failures = 0;
      } catch {
        if (++failures >= 3) throw Error();
        continue;
      }
      if (reply.status === 0 || reply.status === 1) continue;
      if (reply.status === 3) return emit({ type: "expired" });
      if (reply.status !== 2) throw Error();
      const { bot_appid: id, bot_encrypt_secret: encrypted, user_openid: owner } = reply;
      if (!(typeof id === "string" || Number.isSafeInteger(id)) || !/^[1-9]\d{0,19}$/.test(id)
          || typeof encrypted !== "string" || encrypted.length > 1024
          || (owner != null && typeof owner !== "string")) throw Error();
      const payload = Buffer.from(encrypted, "base64");
      if (payload.length <= 28 || payload.toString("base64") !== encrypted) throw Error();
      const aes = await webcrypto.subtle.importKey("raw", key, "AES-GCM", false, ["decrypt"]);
      const plain = await webcrypto.subtle.decrypt(
        { name: "AES-GCM", iv: payload.subarray(0, 12) }, aes, payload.subarray(12));
      const secret = new TextDecoder("utf-8", { fatal: true }).decode(plain);
      return emit({ type: "bound", app_id: String(id), secret, open_id: owner ?? "" });
    }
  } finally {
    key.fill(0);
  }
}

module.exports = { bind };
if (require.main === module && !process.stdin.isTTY && !process.stdout.isTTY) {
  const emit = event => process.stdout.write(JSON.stringify(event) + "\n");
  process.stdin.once("data", input => {
    process.stdin.pause();
    if (input.toString().trim() === "bind") bind(emit).catch(() => emit({ type: "failed" }));
  });
}
