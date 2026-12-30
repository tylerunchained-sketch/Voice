"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter, once } = require("node:events");
const { Session, voice, download } = require("../voice/bridge/qq.cjs");
const silk = require("node:module").createRequire(require.resolve("../voice/bridge/qq.cjs"))("silk-wasm");

function session(config = {}) {
  const bot = new EventEmitter(), out = [], calls = [];
  bot.sendText = bot.send = async (...args) => {
    calls.push(args);
    return { id: "sent-" + calls.length };
  };
  const channel = new Session(bot, { user: "owner", audio: true, ...config }, e => out.push(e));
  bot.emit("ready");
  const msg = { kind: "c2c", rawEventType: "C2C_MESSAGE_CREATE", author: { id: "owner" },
    raw: { author: { user_openid: "owner" } }, messageId: "a", content: "hello" };
  const req = { key: "id", type: "text", user: "owner", anchor: "a", text: "reply" };
  return { channel, bot, out, calls, msg, req };
}

test("QQ idle check sees queued input, offline replay and an outstanding receipt", async () => {
  const { channel, bot, out, msg, req } = session({ lifecycle: true });
  const check = async (online, busy) => {
    const index = out.length;
    await channel.handle({ type: "_idle_check", token: "probe" });
    assert.deepEqual(out[index], { type: "_activity", token: "probe", online, busy });
  };
  await check(true, false);
  bot.emit("disconnected");
  channel.receive(msg);
  await check(false, true);
  bot.emit("resumed");
  await check(true, true);
  await channel.queue;
  await check(true, false);
  let release;
  bot.send = () => new Promise(resolve => { release = resolve; });
  const publishing = channel.handle(req);
  await check(true, true);
  release({ id: "sent" });
  await publishing;
  await check(true, false);
  assert.equal(out.filter(e => e.type === "text").length, 1);
  assert.equal(out.filter(e => e.type === "receipt").length, 1);
});

test("QQ media refuses lookalike hosts, arbitrary ports, non-TLS, oversize or invalid data", async () => {
  for (const url of ["https://qq.com.invalid/x", "http://media.qq.com", "https://127.0.0.1/",
    "https://x@media.qq.com", "https://media.qq.com:4444"]) await assert.rejects(download(url));
  const header = Buffer.from("\x02#!SILK_V3");
  for (const invalid of [Buffer.from([1]), Buffer.from([255, 200]), Buffer.alloc(8),
                         Buffer.from([3, 0, 44]), Buffer.from([255, 255])]) {
    await assert.rejects(voice({ url: "test" }, async () => Buffer.concat([header, invalid])));
  }
});

test("QQ voice uses only top-level attachments and checks quote metadata independently of elements", async () => {
  const { channel, msg, out } = session();
  const calls = [];
  const data = Buffer.from((await silk.encode(Buffer.alloc(4800), 24000)).data);
  channel.get = async url => { calls.push(url); return data; };
  const file = { content_type: "voice", url: "direct" };
  const media = { ...msg, attachments: [file], msgElements: [{ content: "ordinary" }] };
  channel.receive(media);
  await channel.queue;
  assert.equal(out.at(-1).type, "clip");
  const nested = [{ attachments: [{ ...file, url: "nested" }] }];
  for (const [i, event] of [
    { msgType: 103 }, { refMsgIdx: "ref" }, { raw: { ...msg.raw, forwarded: true } },
    { raw: { ...msg.raw, message_reference: {} } }, { messageScene: { ext: ["refMsgIdx:foo"] } },
    { attachments: [], content: "" },
  ].entries()) {
    channel.receive({ ...media, msgElements: nested, messageId: "test" + i, ...event });
  }
  await channel.queue;
  assert.deepEqual(calls, ["direct"]);
});

test("QQ rejects corrupt WAV conversions and falls back to the original SILK", async () => {
  const data = Buffer.from((await silk.encode(Buffer.alloc(4800), 24000)).data);
  const urls = [];
  const result = await voice({ voice_wav_url: "converted", url: "original" }, async url => {
    urls.push(url);
    return url === "converted" ? Buffer.from("RIFF\x0c\0\0\0WAVEJUNK\x08\0\0\0") : data;
  });
  assert.deepEqual(urls, ["converted", "original"]);
  assert.equal(Buffer.from(result.pcm, "base64").length, 3200);
});

test("QQ SILK restores bounded 20 ms DTX slots without feeding empty packets into WASM", async () => {
  const input = Buffer.alloc(9600);
  for (let i = 0; i < input.length; i += 2) input.writeInt16LE(Math.round(Math.sin(i / 20) * 15000), i);
  const data = Buffer.from((await silk.encode(input, 24000)).data);
  const expected = Buffer.from((await silk.decode(data, 16000)).data);
  const header = data.subarray(0, 10), firstEnd = 12 + data.readInt16LE(10);
  const gap = Buffer.alloc(2);
  const withDTX = Buffer.concat([header, gap, data.subarray(10, firstEnd), gap, gap, data.subarray(firstEnd), gap]);
  const result = await voice({ url: "test" }, async () => withDTX);
  assert.deepEqual(Buffer.from(result.pcm, "base64"), Buffer.concat([
    Buffer.alloc(640), expected.subarray(0, 640), Buffer.alloc(1280), expected.subarray(640), Buffer.alloc(640),
  ]));
  for (const invalid of [Buffer.concat([header, gap, gap]), Buffer.concat([data, Buffer.alloc(6000)]),
                         data.subarray(0, data.length - 1), Buffer.concat([header, Buffer.from([1, 0, 0])])]) {
    await assert.rejects(voice({ url: "test" }, async () => invalid));
  }
});

test("QQ C2C rejects foreign IDs and disabled pushes, respects friend removal", async () => {
  const { channel, bot, calls, msg, req } = session();
  channel.receive(msg);
  await channel.handle({ ...req, user: "someone" });
  bot.emit("rawEvent", { eventType: "C2C_MSG_REJECT", data: { openid: "owner" } });
  await channel.handle({ ...req, push: true });
  assert.equal(calls.length, 0);
  await channel.handle(req);
  assert.equal(calls[0][0].target.targetId, "owner");
  bot.emit("rawEvent", { eventType: "C2C_MSG_RECEIVE", data: { openid: "owner" } });
  await channel.handle({ ...req, push: true });
  bot.emit("rawEvent", { eventType: "FRIEND_DEL", data: { openid: "owner" } });
  await channel.handle(req);
  assert.equal(calls.length, 2);
});

test("QQ pre-RESUMED replay is held then de-duplicated, expired replies never become pushes", async () => {
  const { channel, bot, calls, msg, req, out } = session();
  bot.emit("disconnected");
  channel.receive({ ...msg, timestamp: "2001-01-01T00:00:00.000Z" });
  assert.equal(out.at(-1).type, "offline");
  bot.emit("resumed");
  channel.receive(msg);
  await channel.queue;
  assert.equal(out.filter(e => e.type === "text").length, 1);
  await channel.handle(req);
  assert.equal(calls.length, 0);
  assert.equal(out.at(-1).type, "failed");
});

test("QQ stopping a clip during upload suppresses the media message", async () => {
  const { channel, bot, calls, msg, req, out } = session();
  channel.receive(msg);
  const uploading = once(bot, "uploading");
  let done;
  bot.uploadMedia = () => new Promise(resolve => { done = resolve; bot.emit("uploading"); });
  const upload = channel.handle({ ...req, type: "voice", pcm: Buffer.alloc(4800).toString("base64") });
  await uploading;
  await channel.handle({ key: req.key, type: "cancel" });
  done({ file_info: "uploaded" });
  await upload;
  assert.equal(calls.length, 0);
  assert.equal(out.at(-1).type, "failed");
});

test("QQ owner stop takes priority even when the replay queue is full", async () => {
  const { channel, bot, msg, out } = session();
  bot.emit("disconnected");
  for (let n = 0; n < 32; n++) channel.receive({ ...msg, messageId: String(n) });
  channel.receive({ ...msg, content: "!stop", raw: {author: { user_openid: "stranger" }} });
  channel.receive({ ...msg, content: "!stop", raw: { ...msg.raw, forwarded: true } });
  assert.equal(channel.replay.length, 32);
  assert.equal(out.at(-1).type, "busy");
  channel.receive({ ...msg, content: "！STOP" });
  channel.receive({ ...msg, messageId: "after", content: "new" });
  bot.emit("resumed");
  channel.receive({ ...msg, messageId: "31" });
  await channel.queue;
  assert.deepEqual(out.filter(e => e.type === "text").map(e => e.text), ["！STOP", "new"]);
});

test("QQ !stop overtakes pending voice downloads and suppresses stale input", async () => {
  const { channel, out, msg } = session();
  let release;
  channel.get = () => new Promise(resolve => { release = resolve; });
  channel.receive({ ...msg, attachments: [{ content_type: "audio/wav", url: "fixture" }] });
  const before = channel.queue;
  await Promise.resolve();
  channel.receive({ ...msg, messageId: "b", content: "!stop" });
  assert.equal(out.at(-1).text, "!stop");
  release(Buffer.from("RIFF"));
  await before;
  assert.deepEqual(out.map(e => e.type), ["ready", "text"]);
});
