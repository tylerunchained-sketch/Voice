"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { spawn, spawnSync } = require("node:child_process");
const { createRequire } = require("node:module");
const entry = require.resolve("../voice/bridge/bridge.cjs");
const { VoiceReceiver, VoiceConnectionStatus, EndBehaviorType } = createRequire(entry)("@discordjs/voice");
const { Bridge } = require(entry);
const { FRAME_BYTES } = require("../voice/bridge/audio.cjs");
const { MUTE_MS, SETUP_TIMEOUT_MS } = require("../voice/bridge/media.cjs");
const { Clock } = require("./discord_helpers.cjs");

const next = () => new Promise(resolve => setImmediate(resolve));
const connect = { type: "connect", guild: "1", user: "2", channels: ["3"], voice: "", barge: true };
const owner = { id: "2", bot: false };
const bot = { id: "5", bot: true };
const guest = { id: "6", bot: false };
const text = { type: "text", channel: "3", text: "Hello", id: "client-1" };
const message = { guildId: "1", channelId: "3", author: owner, id: "in", content: "你好" };

async function fixture(t, config = {}, options = {}) {
  const clock = new Clock(), events = [], sent = [], connections = [], joins = [], fetched = [];
  const client = new EventEmitter();
  const leaves = [];
  const guild = {
    id: "1", available: true, voiceStates: { cache: new Map() },
    voiceAdapterCreator: () => ({
      sendPayload(packet) {
        if (options.offline) return false;
        leaves.push(packet);
        if (!options.deferLeave) member(bot.id, null);
        return true;
      },
      destroy() {},
    }),
  };
  const member = (id, channelId, selfMute = false) => {
    const before = guild.voiceStates.cache.get(id) || { id, guild, channelId: null, selfMute: false };
    const after = { id, guild, channelId, selfMute };
    guild.voiceStates.cache.set(id, after);
    client.emit("voiceStateUpdate", before, after);
  };
  if (options.inside) member(owner.id, "4");
  client.user = bot;
  client.guilds = { cache: new Map([["1", guild]]) };
  client.channels = { fetch: async (id) => {
    fetched.push(id);
    if (options.fetchBlock) await options.fetchBlock;
    return {
      id, guildId: options.wrongGuild ? "8" : "1", type: id === "4" ? 2 : 0,
      permissionsFor: () => ({ has: name => !options.denied?.[id]?.includes(name) }),
      isTextBased: () => id !== "4",
      async send(data) {
        const response = {
          id: options.receipts ? String(110000000000000000n + BigInt(sent.length)) : "mid-" + sent.length,
          channelId: id, guildId: "1", author: bot, content: data.content,
          async edit(update) {
            if (options.failEdit) throw new Error("private text or token");
            sent.push({ id, kind: "edit", data: update });
            this.content = update.content;
            return this;
          },
        };
        sent.push({ id, kind: "send", data, response });
        if (options.block) await options.block;
        return response;
      },
    };
  } };
  client.destroy = async () => { client.closed = true; };
  client.login = async () => {
    if (options.badLogin) throw new Error("private text or token");
    if (!options.hang) client.emit("clientReady");
  };
  const sdk = {
    VoiceConnectionStatus, EndBehaviorType,
    joinVoiceChannel(params) {
      joins.push(params);
      if (!options.signalling) member(bot.id, "4");
      const conn = new EventEmitter();
      conn.state = { status: options.signalling ? VoiceConnectionStatus.Signalling : VoiceConnectionStatus.Ready };
      conn.voicePrivacyCode = options.noDave ? undefined : "test";
      conn.receiver = new VoiceReceiver(conn);
      conn.played = [];
      conn.playOpusPacket = (packet) => { conn.played.push(packet); return true; };
      conn.setSpeaking = () => {};
      conn.destroy = (send = true) => {
        if (send) guild.voiceAdapterCreator().sendPayload({ op: 4, d: { guild_id: "1", channel_id: null } });
        conn.state.status = VoiceConnectionStatus.Destroyed;
        conn.emit("stateChange");
      };
      connections.push(conn);
      return conn;
    },
  };
  const bridge = new Bridge({
    clock, emit: event => events.push(event), token: () => "unit-test", clientFor: () => client,
    getVoiceSdk: () => sdk, makeCodec: options.makeCodec,
  });
  t.after(() => bridge.close());
  bridge.receive({ ...connect, ...config });
  await next();
  return {
    bridge, client, events, clock, sent, joins, connections, fetched, member, guild, leaves,
    pcm: (gen, frames = 2) => bridge.receive({
      type: "pcm", gen, pcm: Buffer.alloc(FRAME_BYTES * frames, 0x1f).toString("base64"),
    }),
  };
}

test("import and no-token CLI are offline; invalid JSON never echoes the payload", () => {
  const run = (args, input) => {
    const result = spawnSync(process.execPath, args, {
      input, encoding: "utf8", env: { SystemRoot: process.env.SystemRoot || "" }, timeout: 5000,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stderr, "");
    assert.doesNotMatch(result.stdout, /sensitive/);
    return result.stdout;
  };
  assert.equal(run(["-e", "require(" + JSON.stringify(entry) + ")"], ""), "");
  assert.equal(run([entry], '{"type":"close"}\n'), "");
  assert.equal(JSON.parse(run([entry], "sensitive\n")).type, "error");
  assert.match(JSON.parse(run([entry], JSON.stringify(connect) + "\n")).message, /VOICE_DISCORD_TOKEN/);
});

test("close exits while the parent still holds its pipe open", { timeout: 5000 }, async t => {
  const child = spawn(process.execPath, [entry], {
    env: { SystemRoot: process.env.SystemRoot || "" }, stdio: ["pipe", "pipe", "pipe"],
  });
  t.after(() => { if (child.exitCode === null) child.kill(); });
  const exit = new Promise((resolve, reject) => {
    child.once("exit", resolve);
    child.once("error", reject);
  });
  child.stdin.write('{"type":"close"}\n');
  assert.equal(await exit, 0);
});

test("the installed discord.js client serializes panel controls and disables mentions without logging in", () => {
  const source = [
    "const load = require('node:module').createRequire(" + JSON.stringify(entry) + ");",
    "const { createClient } = load('./bridge.cjs');",
    "const { panelView } = load('./text.cjs');",
    "const { MessagePayload, GatewayIntentBits: I } = load('discord.js');",
    "const assert = require('node:assert/strict');",
    "const client = createClient({ channels: ['3'], voice: '4' });",
    "assert(client.options.intents.has([I.Guilds, I.GuildMessages, I.MessageContent, I.GuildVoiceStates]));",
    "const view = panelView({text:'@everyone',models:['m']},'已连接');",
    "const { body } = new MessagePayload({ client }, view.body).resolveBody();",
    "assert.deepEqual(body.allowed_mentions, { parse: [], replied_user: false });",
    "assert.match(body.components[0].components[0].custom_id, /^voice:/);",
    "assert.equal(body.components[2].components[0].options[0].value, '0');",
    "void client.destroy();",
  ].join("\n");
  const child = spawnSync(process.execPath, ["-e", source], {
    encoding: "utf8", env: { SystemRoot: process.env.SystemRoot || "" }, timeout: 5000,
  });
  assert.equal(child.status, 0, child.stderr);
  assert.equal(child.stdout, "");
});

test("configuration, lookup, login, timeout and close during connection use sanitized errors", async t => {
  for (const [config, options] of [
    [{ guild: "1e5" }, {}], [{ channels: [] }, {}], [{ user: bot.id }, {}],
    [{}, { wrongGuild: true }], [{}, { badLogin: true }], [{}, { hang: true }],
  ]) {
    const s = await fixture(t, config, options);
    s.clock.advance(41_000);
    assert.deepEqual(s.events.map(e => e.type), ["error"]);
    assert.doesNotMatch(JSON.stringify(s.events), /private/);
    assert.equal(s.clock.jobs.size, 0);
  }
  const s = await fixture(t, {}, { hang: true });
  s.bridge.receive({ type: "close" });
  s.client.emit("clientReady");
  s.clock.advance(60_000);
  await next();
  assert.deepEqual(s.events, []);
  assert.equal(s.client.closed, true);
});

test("only selected user, guild, channels and reactions to this bot reach Python", async t => {
  const s = await fixture(t, { channels: ["3", "7"] });
  for (const patch of [{ guildId: "8" }, { channelId: "9" }, { author: guest }, { author: bot },
    { author: { id: owner.id, bot: true } }, { webhookId: "101" }, { system: true }, { content: "  " }]) {
    s.client.emit("messageCreate", { ...message, ...patch });
  }
  s.client.emit("messageCreate", message);
  s.client.emit("messageCreate", message);
  s.client.emit("messageCreate", { ...message, id: "other", channelId: "7", content: "!reset" });
  const reaction = { emoji: { name: "🌻" }, message: { ...message, author: bot } };
  s.client.emit("messageReactionAdd", reaction, guest);
  s.client.emit("messageReactionAdd", { ...reaction, message }, owner);
  s.client.emit("messageReactionAdd", { ...reaction, message: { ...message, channelId: "9" } }, owner);
  s.client.emit("messageReactionAdd", reaction, owner);
  await next();
  assert.deepEqual(s.events.slice(1), [
    { type: "text", channel: "3", id: "in", text: "你好" },
    { type: "text", channel: "7", id: "other", text: "!new" },
    { type: "reaction", channel: "3", emoji: "🌻", excerpt: "你好" },
  ]);
  s.bridge.receive({ ...text, channel: "8" });
  assert.equal(s.events.at(-1).type, "error");
  assert.equal(s.sent.length, 0);
});

test("send-only ignores incoming messages, receive-only forwards commands as text and sends nothing", async t => {
  const send = await fixture(t, { sendOnly: true });
  send.client.emit("messageCreate", message);
  send.bridge.receive(text);
  await send.bridge.text.pending;
  assert.deepEqual(send.events, [{ type: "ready", voiceActive: false }, { type: "sent", id: text.id }]);
  assert.equal(send.sent.length, 1);
  const receive = await fixture(t, { receiveOnly: true, voice: "4" }, { inside: true });
  receive.client.emit("messageCreate", { ...message, content: "!leave" });
  assert.equal(receive.events.at(-1).text, "!leave");
  assert.equal(receive.bridge.voice.current(), receive.connections[0]);
  assert.equal(receive.sent.length, 0);
});

test("long replies preserve Unicode and complete the final snapshot after an outstanding send", async t => {
  const hold = Promise.withResolvers();
  const s = await fixture(t, {}, { block: hold.promise });
  s.bridge.receive({ ...text, gen: 1, final: false, text: "typing" });
  await next();
  s.bridge.receive({ ...text, id: "obsolete", gen: 1, final: false, text: "typing..." });
  const final = "中".repeat(1999) + "🌻" + "😀".repeat(1100) + "\n@everyone <@123>";
  s.bridge.receive({ ...text, gen: 1, final: true, id: "done", text: final });
  hold.resolve();
  await s.bridge.text.pending;
  assert.deepEqual(s.sent.map(m => m.kind), ["send", "edit", "send", "send"]);
  assert.equal(s.sent.slice(1).map(m => m.data.content).join(""), final);
  for (const { data } of s.sent) {
    assert.ok(data.content.length <= 2000 && data.content.isWellFormed());
    assert.deepEqual(data.allowedMentions, { parse: [], repliedUser: false });
  }
  assert.deepEqual(s.events.slice(1), [{ type: "sent", id: "done" }]);
  assert.equal(s.bridge.text.drafts.size, 0);
});

test("cancelled or closed streams cannot send tails, stale edits or success acknowledgements", async t => {
  for (const type of ["close", "cancel_text"]) {
    const hold = Promise.withResolvers();
    const s = await fixture(t, {}, { block: hold.promise });
    s.bridge.receive({ ...text, text: "x".repeat(4001), gen: 9, final: true });
    await next();
    s.bridge.receive({ type, gen: 9 });
    s.bridge.receive({ ...text, gen: 9, final: false });
    hold.resolve();
    await s.bridge.text.pending;
    assert.equal(s.sent.length, 1);
    assert.equal(s.events.length, 1);
  }
});

test("an automatic edit failure identifies the request, does not resend and leaks no payload", async t => {
  const s = await fixture(t, {}, { failEdit: true });
  s.bridge.receive({ ...text, text: "first", gen: 1, final: false });
  await s.bridge.text.pending;
  s.bridge.receive({ ...text, gen: 1, final: true, id: "complete" });
  await s.bridge.text.pending;
  assert.equal(s.events.at(-1).type, "error");
  assert.equal(s.events.at(-1).id, "complete");
  assert.doesNotMatch(JSON.stringify(s.events), /private/);
  assert.equal(s.sent.length, 1);
  assert.equal(s.bridge.closed, true);
});

test("native panel pages and selectors dispatch only current, preconfigured actions from its owner", async t => {
  const s = await fixture(t);
  s.bridge.receive({
    type: "panel", id: "panel", channel: "3", text: "设置", barge: true, outdoor: false,
    profiles: ["default", "two"], models: Array.from({ length: 55 }, (_, i) => "m" + i),
    efforts: ["high"], providers: ["local"], asr: ["test"],
  });
  await s.bridge.text.pending;
  const controls = () => s.sent.at(-1).data.components.flatMap(r => r.components);
  let acknowledged = 0, expired = 0, sequence = 0;
  const click = async (component, fields) => {
    s.client.emit("interactionCreate", {
      id: "ctl-" + ++sequence, guildId: "1", channelId: "3", user: owner, message: s.sent[0].response,
      customId: component.custom_id, isMessageComponent: () => true,
      deferUpdate: async () => acknowledged++, reply: async () => expired++, ...fields,
    });
    await next();
    await s.bridge.text.pending;
  };
  const barge = controls().find(c => c.label === "插话开");
  await click(barge, { user: guest });
  await click(barge, { channelId: "7" });
  await click(barge);
  assert.equal(s.events.at(-1).text, "!bargein off");
  const profiles = controls().find(c => c.placeholder === "频道");
  await click(profiles, { values: ["1"] });
  assert.equal(s.events.at(-1).text, "!channel two");
  await click(profiles, { values: ["!new"] });
  assert.equal(expired, 1);
  assert.ok(controls().every(c => !c.options || c.options.length <= 25));
  await click(controls().find(c => c.label === "下一页"));
  assert.equal(s.sent.at(-1).kind, "edit");
  await click(barge);
  assert.equal(expired, 2);
  await click(controls().find(c => c.placeholder?.startsWith("模型")), { values: ["4"] });
  assert.equal(s.events.at(-1).text, "!model m54");
  assert.equal(acknowledged, 4);
});

test("selected voice follows the user, binds only their receiver, and commits on stable self mute", async t => {
  const s = await fixture(t, { channels: [], voice: "4" });
  assert.deepEqual(s.events.map(e => e.type), ["ready", "voice"]);
  assert.equal(s.events.at(-1).active, false);
  s.member(guest.id, "4");
  s.member(owner.id, "8");
  assert.equal(s.joins.length, 0);
  s.member(owner.id, "4");
  const conn = s.connections[0];
  assert.deepEqual([...conn.receiver.subscriptions.keys()], [owner.id]);
  assert.equal(s.joins[0].selfDeaf, false);
  assert.equal(s.joins[0].daveEncryption, true);
  assert.equal(s.events.at(-1).active, true);
  s.member(owner.id, "4", true);
  s.clock.advance(MUTE_MS - 1);
  s.member(owner.id, "4", false);
  s.clock.advance(100);
  assert.equal(s.events.filter(e => e.type === "commit").length, 0);
  s.member(owner.id, "4", true);
  s.clock.advance(MUTE_MS);
  s.member(owner.id, "4", false);
  s.member(owner.id, "4", true);
  s.member(owner.id, null);
  s.clock.advance(1000);
  assert.equal(s.events.filter(e => e.type === "commit").length, 1);
  assert.equal(s.events.at(-1).active, false);
  assert.equal(conn.state.status, VoiceConnectionStatus.Destroyed);
  assert.equal(s.clock.jobs.size, 0);
});

test("offline SDK receiver accepts real Opus from bridge playback, obeys barge setting and ignores old links", async t => {
  const s = await fixture(t, { voice: "4", barge: false }, { inside: true });
  const conn = s.connections[0], stream = conn.receiver.subscriptions.get(owner.id);
  s.pcm(1, 10);
  s.clock.advance(40);
  stream.push(conn.played[0]);
  await next();
  assert.equal(s.events.some(e => e.type === "audio"), false);
  s.bridge.receive({ type: "barge", enabled: true });
  stream.push(conn.played[1]);
  await next();
  assert.equal(s.events.at(-1).type, "audio");
  assert.equal(Buffer.from(s.events.at(-1).pcm, "base64").length, 640);
  s.client.emit("messageCreate", { ...message, content: "!stop" });
  assert.equal(s.events.at(-1).type, "interrupt");
  s.clock.advance(150);
  assert.equal(conn.played.length, 3 + 5);
  s.member(bot.id, "8");
  stream.emit("data", conn.played[2]);
  s.pcm(1);
  s.clock.advance(150);
  assert.equal(s.events.filter(e => e.type === "audio").length, 1);
  assert.equal(conn.played.length, 8);
  assert.equal(s.events.at(-1).active, false);
  assert.equal(s.clock.jobs.size, 0);
});

test("DAVE setup timeout preserves text, a fresh join works and gateway loss retires the pending PCM", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true, noDave: true });
  assert.equal(s.connections[0].receiver.subscriptions.size, 0);
  s.clock.advance(SETUP_TIMEOUT_MS + 120);
  assert.equal(s.events.at(-1).active, false);
  assert.match(s.events.at(-1).message, /DAVE/);
  s.client.emit("messageCreate", message);
  assert.equal(s.events.at(-1).text, "你好");
  s.client.emit("messageCreate", { ...message, id: "join", content: "!join" });
  s.connections[1].voicePrivacyCode = "test";
  s.clock.advance(120);
  assert.equal(s.events.at(-1).active, true);
  s.pcm(1, 15);
  s.clock.advance(20);
  s.client.emit("shardReconnecting");
  assert.deepEqual(s.events.at(-2), { type: "drained", gen: 1, ms: 40, uncertain: true, failed: true });
  assert.equal(s.events.at(-1).active, false);
  s.client.emit("shardResume");
  s.connections[2].voicePrivacyCode = "test";
  s.clock.advance(120);
  s.pcm(1);
  s.clock.advance(120);
  assert.equal(s.connections[2].played.length, 0);
  s.client.emit("shardReconnecting");
  s.clock.advance(16_000);
  assert.equal(s.events.at(-1).type, "error");
  assert.equal(s.clock.jobs.size, 0);
});

test("temporarily unready voice discards the old input and reattaches once; receiver errors detach cleanly", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true });
  const conn = s.connections[0], old = conn.receiver.subscriptions.get(owner.id);
  conn.voicePrivacyCode = null;
  s.clock.advance(120);
  await next();
  assert.equal(s.events.at(-1).active, false);
  assert.equal(old.destroyed, true);
  conn.voicePrivacyCode = "test";
  s.clock.advance(120);
  assert.equal(s.events.at(-1).active, true);
  const current = conn.receiver.subscriptions.get(owner.id);
  assert.notEqual(current, old);
  current.destroy(new Error("private"));
  await next();
  assert.equal(s.events.at(-1).active, false);
  assert.equal(s.clock.jobs.size, 0);
  assert.doesNotMatch(JSON.stringify(s.events), /private/);
});

test("a synchronous disconnect and ready pair waits for the old SDK subscription to close", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true });
  const conn = s.connections[0], old = conn.receiver.subscriptions.get(owner.id);
  conn.state.status = VoiceConnectionStatus.Connecting;
  conn.emit("stateChange");
  conn.state.status = VoiceConnectionStatus.Ready;
  conn.emit("stateChange");
  assert.equal(s.events.at(-1).active, false);
  await next();
  s.clock.advance(120);
  assert.equal(s.events.at(-1).active, true);
  assert.equal(old.destroyed, true);
  assert.notEqual(conn.receiver.subscriptions.get(owner.id), old);
  s.pcm(7, 20);
  s.clock.advance(20);
  s.client.emit("shardDisconnect", {});
  s.clock.advance(1000);
  assert.equal(s.events.at(-1).type, "error");
  assert.equal(conn.played.length, 2);
  assert.equal(s.clock.jobs.size, 0);
});

test("full-width commands, explicit stop acknowledgement, manual leave and transcript reactions", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true });
  s.pcm(1, 20);
  s.clock.advance(40);
  let reacted;
  s.client.emit("messageCreate", {
    ...message, content: "！stop", react: async emoji => { reacted = emoji; },
  });
  assert.equal(reacted, "🛑");
  assert.equal(s.events.at(-2).ms, 60);
  assert.equal(s.events.at(-1).type, "interrupt");
  s.client.emit("messageCreate", { ...message, id: "leave", content: "！leave" });
  s.client.emit("shardReconnecting");
  s.client.emit("shardReady");
  assert.equal(s.connections.length, 1);
  s.client.emit("messageCreate", { ...message, id: "control", content: "！model xyz" });
  s.client.emit("messageCreate", { ...message, id: "normal", content: "！是真的" });
  assert.deepEqual(s.events.slice(-2).map(e => e.text), ["!model xyz", "！是真的"]);
  for (const content of ["🎙️ 语音回显", "a    b"]) {
    s.client.emit("messageReactionAdd", { emoji: { id: "17", name: "ok" },
      message: { ...message, author: bot, content } }, owner);
  }
  await next();
  assert.deepEqual(s.events.filter(e => e.type === "reaction"),
    [{ type: "reaction", channel: "3", emoji: ":ok:", excerpt: "a b" }]);
});

test("recovering a shard flushes OP4 and waits for a confirmed departure even when the owner has left", async t => {
  for (const inside of [true, false]) {
    const options = { inside: true, deferLeave: true };
    const s = await fixture(t, { voice: "4" }, options);
    options.offline = true;
    s.client.emit("shardReconnecting");
    if (!inside) s.member(owner.id, null);
    assert.equal(s.leaves.length, 0);
    options.offline = false;
    s.client.emit("shardResume");
    assert.equal(s.leaves.length, 1);
    assert.equal(s.leaves[0].op, 4);
    assert.equal(s.leaves[0].d.channel_id, null);
    assert.equal(s.joins.length, 1);
    s.member(bot.id, null);
    assert.equal(s.joins.length, inside ? 2 : 1);
    assert.equal(s.bridge.voice.current(), inside ? s.connections[1] : null);
  }
});

test("rapid user moves and manual leave/join survive stale bot departures, while a real removal stops voice", async t => {
  for (const manual of [true, false]) {
    const options = { inside: true, deferLeave: true };
    const s = await fixture(t, { voice: "4" }, options);
    options.signalling = true;
    if (manual) {
      s.client.emit("messageCreate", { ...message, content: "!leave" });
      s.client.emit("messageCreate", { ...message, id: "join", content: "!join" });
    } else {
      s.member(owner.id, null);
      s.member(owner.id, "4");
    }
    s.member(bot.id, null);
    const nextConn = s.connections[1];
    assert.equal(nextConn.state.status, VoiceConnectionStatus.Signalling);
    s.member(bot.id, null);
    assert.equal(nextConn.state.status, VoiceConnectionStatus.Signalling);
    s.member(bot.id, "4");
    nextConn.state.status = VoiceConnectionStatus.Ready;
    nextConn.emit("stateChange");
    assert.equal(s.bridge.voice.current(), nextConn);
    s.member(bot.id, null);
    assert.equal(nextConn.state.status, VoiceConnectionStatus.Destroyed);
    assert.equal(s.bridge.voice.current(), null);
  }
});

test("a newer cancellation retires all earlier drafts, pending sends and outstanding long tails", async t => {
  const hold = Promise.withResolvers();
  const s = await fixture(t, {}, { block: hold.promise });
  s.bridge.receive({ ...text, text: "x".repeat(5000), gen: 2, final: true });
  await next();
  s.bridge.receive({ ...text, gen: 3, final: false });
  s.bridge.receive({ type: "cancel_text", gen: 4 });
  s.bridge.receive({ ...text, gen: 3, final: true });
  s.bridge.receive({ ...text, id: "fresh", text: "fresh", gen: 5, final: true });
  hold.resolve();
  await s.bridge.text.pending;
  assert.deepEqual(s.sent.map(m => m.data.content.length), [2000, 5]);
  assert.deepEqual(s.events.slice(1), [{ type: "sent", id: "fresh" }]);
  assert.equal(s.bridge.text.drafts.size, 0);
});

test("typed and panel stops retire text immediately even before Discord acknowledges the click", async t => {
  for (const button of [false, true]) {
    const options = {}, hold = Promise.withResolvers(), ack = Promise.withResolvers();
    const s = await fixture(t, {}, options);
    if (button) {
      s.bridge.receive({ type: "panel", id: "panel", channel: "3", text: "设置" });
      await s.bridge.text.pending;
    }
    options.block = hold.promise;
    s.bridge.receive({ ...text, text: "x".repeat(5000), gen: 1, final: true });
    await next();
    if (button) {
      const panel = s.sent[0];
      s.client.emit("interactionCreate", {
        id: "button", guildId: "1", channelId: "3", user: owner, message: panel.response,
        customId: panel.data.components[0].components[0].custom_id, isMessageComponent: () => true,
        deferUpdate: () => ack.promise,
      });
    } else {
      s.client.emit("messageCreate", { ...message, content: "!stop" });
    }
    assert.equal(s.bridge.text.drafts.size, 0);
    assert.equal(s.events.at(-1).type, "interrupt");
    hold.resolve();
    await s.bridge.text.pending;
    ack.resolve();
    await next();
    assert.equal(s.sent.filter(m => m.data.content.startsWith("x")).length, 1);
    assert.equal(s.events.some(e => e.id === text.id), false);
  }
});

test("real Guild adapter and VoiceConnection recover from a rejected leave without a network transport", t => {
  const { Guild, Status } = createRequire(entry)("discord.js");
  const sdk = createRequire(entry)("@discordjs/voice");
  const { VoiceLink } = require("../voice/bridge/media.cjs");
  const clock = new Clock(), sent = [], adapters = new Map();
  const shard = { status: Status.Ready, send: data => sent.push(data.d.channel_id) };
  const guild = Object.create(Guild.prototype);
  const cache = new Map([[owner.id, { channelId: "4" }]]);
  Object.defineProperties(guild, {
    id: { value: "88" }, shard: { value: shard }, client: { value: { voice: { adapters } } },
    voiceStates: { value: { cache } },
  });
  const link = new VoiceLink({
    guild, userId: owner.id, botId: bot.id, voiceId: "4", barge: true, clock, sdk, emit: () => {},
  });
  t.after(() => link.leave(null, false));
  const state = channelId => {
    const before = cache.get(bot.id) || {};
    const after = { guild, id: bot.id, channelId };
    cache.set(bot.id, after);
    adapters.get(guild.id)?.onVoiceStateUpdate({
      guild_id: guild.id, user_id: bot.id, channel_id: channelId, session_id: "simulated",
    });
    link.stateChanged(before, after);
  };
  // Only deliver the state event. No server endpoint is ever supplied to the SDK.
  assert.equal(link.join(), true);
  state("4");
  assert.equal(link.conn.state.status, VoiceConnectionStatus.Signalling);
  shard.status = Status.Connecting;
  link.suspend();
  assert.equal(adapters.size, 0);
  assert.equal(sdk.getVoiceConnection(guild.id), undefined);
  link.resume(guild);
  assert.deepEqual(sent, ["4"]);
  shard.status = Status.Ready;
  clock.advance(120);
  assert.deepEqual(sent, ["4", null]);
  assert.equal(adapters.size, 0);
  state(null);
  assert.deepEqual(sent, ["4", null, "4"]);
  assert.equal(adapters.size, 1);
  state(null);
  assert.equal(link.conn.state.status, VoiceConnectionStatus.Signalling);
  state("4");
  state(null);
  assert.equal(adapters.size, 0);
  assert.equal(link.conn, null);
});

test("gateway loss during setup invalidates an outstanding lookup and replays only selected inbound events", async t => {
  const pending = Promise.withResolvers();
  const options = { fetchBlock: pending.promise };
  const s = await fixture(t, {}, options);
  s.client.emit("shardReconnecting");
  s.client.emit("messageCreate", { ...message, id: "unrelated", author: guest });
  s.client.emit("messageCreate", message);
  s.client.emit("messageCreate", message);
  s.client.emit("messageReactionAdd", { message: { ...message, author: bot }, emoji: { name: "ok" } }, owner);
  options.fetchBlock = null;
  s.client.emit("shardResume");
  await next();
  pending.resolve();
  await next();
  assert.deepEqual(s.events.map(e => e.type), ["ready", "text", "reaction"]);
  assert.equal(s.events[1].id, message.id);
  assert.deepEqual(s.fetched, ["3", "3"]);
  assert.equal(s.clock.jobs.size, 0);
});

test("gateway replay and guild availability are separate barriers; an in-progress reaction is not lost", async t => {
  const hold = Promise.withResolvers();
  const s = await fixture(t, { voice: "4" }, { inside: true });
  const partial = { ...message, author: bot, partial: true, fetch: () => hold.promise };
  s.client.emit("messageReactionAdd", { message: partial, emoji: { name: "up" } }, owner);
  s.guild.available = false;
  s.client.emit("guildUnavailable", s.guild);
  s.client.emit("shardReconnecting");
  hold.resolve({ ...message, author: bot });
  await next();
  s.client.emit("messageCreate", message);
  s.client.emit("messageReactionAdd", { message: { ...message, author: bot }, emoji: { name: "yes" } }, owner);
  s.client.emit("shardResume");
  assert.equal(s.events.some(e => e.type === "reaction" || e.type === "text"), false);
  assert.equal(s.connections.length, 1);
  s.guild.available = true;
  s.client.emit("guildAvailable", s.guild);
  assert.equal(s.connections.length, 2);
  assert.deepEqual(s.events.slice(-3).map(e => e.emoji || e.text), ["up", "你好", "yes"]);
  s.clock.advance(17_000);
  assert.equal(s.bridge.closed, false);
});

test("access checks retain readable channels, support listening without Speak and report failed sends by id", async t => {
  const s = await fixture(t, { channels: ["3", "7", "9"], voice: "4" }, {
    inside: true, denied: { 3: ["SendMessages"], 4: ["Speak"], 7: ["ViewChannel"] },
  });
  assert.equal(s.joins[0].selfMute, true);
  assert.equal(s.events.at(-1).canSpeak, false);
  assert.equal(s.events.at(-1).active, true);
  s.client.emit("messageCreate", { ...message, channelId: "7" });
  s.client.emit("messageCreate", message);
  assert.deepEqual(s.events.filter(e => e.type === "text").map(e => e.channel), ["3"]);
  s.pcm(1);
  assert.equal(s.events.at(-1).failed, true);
  assert.equal(s.connections[0].played.length, 0);
  s.bridge.receive(text);
  assert.equal(s.events.at(-1).type, "notice");
  assert.equal(s.events.at(-1).failed, true);
  assert.equal(s.events.at(-1).id, text.id);
  s.bridge.receive({ ...text, channel: "9", id: "good" });
  await s.bridge.text.pending;
  assert.deepEqual(s.events.at(-1), { type: "sent", id: "good" });
  assert.deepEqual(s.sent.map(m => m.id), ["9"]);
  assert.equal(s.bridge.closed, false);
});

test("a missing voice permission preserves text; send-only and receive-only enforce independent capabilities", async t => {
  const mixed = await fixture(t, { voice: "4" }, { inside: true, denied: { 4: ["Connect"] } });
  assert.equal(mixed.events[0].type, "ready");
  assert.match(mixed.events[1].message, /连接权限/);
  assert.equal(mixed.connections.length, 0);
  mixed.bridge.receive(text);
  await mixed.bridge.text.pending;
  assert.deepEqual(mixed.events.at(-1), { type: "sent", id: text.id });
  const send = await fixture(t, { sendOnly: true }, { denied: { 3: ["SendMessages"] } });
  assert.equal(send.events[0].type, "error");
  assert.match(send.events[0].message, /发送消息权限/);
  const receive = await fixture(t, { receiveOnly: true, voice: "4" }, {
    inside: true, denied: { 3: ["SendMessages"], 4: ["Speak"] },
  });
  assert.equal(receive.joins[0].selfMute, true);
  assert.equal(receive.events.some(e => e.type === "notice"), false);
  receive.bridge.receive(text);
  assert.equal(receive.events.at(-1).failed, true);
  assert.equal(receive.events.at(-1).id, text.id);
  assert.equal(receive.sent.length, 0);
  assert.equal(receive.bridge.closed, false);
  const conflict = await fixture(t, { receiveOnly: true, sendOnly: true });
  assert.equal(conflict.events[0].type, "error");
  assert.deepEqual(conflict.fetched, []);
});

test("empty panel options and expired or duplicate interactions leave the gateway usable", async t => {
  const s = await fixture(t);
  s.bridge.receive({ type: "panel", channel: "3", models: [null, "", " "], efforts: "not-a-list" });
  await s.bridge.text.pending;
  const panel = s.sent[0];
  assert.equal(panel.data.components.length, 1);
  assert.doesNotMatch(panel.data.content, /undefined|null/);
  for (const code of [10062, 40060]) {
    const failure = async () => { throw Object.assign(new Error("private"), { code }); };
    s.client.emit("interactionCreate", {
      id: "late" + code, guildId: "1", channelId: "3", user: owner, message: panel.response,
      customId: panel.data.components[0].components[1].custom_id, isMessageComponent: () => true,
      deferUpdate: failure, reply: failure,
    });
    await next();
  }
  assert.equal(s.bridge.closed, false);
  s.client.emit("messageCreate", message);
  assert.deepEqual(s.events.slice(1), [{ type: "text", channel: "3", id: message.id, text: message.content }]);
});

test("one bad Opus packet resets only the decoder; the next packet arrives without a rejoin", async t => {
  let freed = 0;
  const s = await fixture(t, { voice: "4" }, {
    inside: true,
    makeCodec: () => ({
      decode(packet) {
        if (!packet[0]) throw new Error("private codec detail");
        return Buffer.alloc(FRAME_BYTES);
      },
      delete() { freed++; },
    }),
  });
  const stream = s.connections[0].receiver.subscriptions.get(owner.id);
  stream.emit("data", Buffer.from([0]));
  stream.emit("data", Buffer.from([1]));
  assert.equal(freed, 1);
  assert.equal(s.connections.length, 1);
  assert.equal(s.bridge.voice.current(), s.connections[0]);
  assert.equal(s.events.at(-2).type, "notice");
  assert.equal(s.events.at(-1).type, "audio");
  assert.doesNotMatch(JSON.stringify(s.events), /private/);
});

test("only direct attachments from the selected author are forwarded as metadata, including empty captions", async t => {
  const s = await fixture(t);
  const file = { name: "a.txt", description: "说明", url: "https://example.invalid/a", size: 7 };
  const attachments = new Map([["a", { ...file, proxyURL: "unused" }]]);
  const snapshots = [{ attachments: new Map([["third", { name: "secret" }]]) }];
  s.client.emit("messageCreate", { ...message, author: guest, content: "", attachments });
  s.client.emit("messageCreate", { ...message, channelId: "9", content: "", attachments });
  s.client.emit("messageCreate", { ...message, content: "", messageSnapshots: snapshots });
  s.client.emit("messageCreate", { ...message, content: "", attachments, messageSnapshots: snapshots });
  s.client.emit("messageCreate", { ...message, content: "照片", id: "two", attachments });
  assert.deepEqual(s.events.slice(1), [
    { type: "text", channel: "3", id: message.id, text: "", attachments: [file] },
    { type: "text", channel: "3", id: "two", text: "照片", attachments: [file] },
  ]);
  assert.equal(s.sent.length, 0);
});

test("a cancelled REST request can fail after the next reply starts without aborting the bridge", async t => {
  const hold = Promise.withResolvers(), options = { block: hold.promise };
  const s = await fixture(t, {}, options);
  s.bridge.receive({ ...text, text: "x".repeat(4500), gen: 1, final: true });
  await next();
  s.bridge.receive({ type: "cancel_text", gen: 2 });
  options.block = null;
  s.bridge.receive({ ...text, text: "next", id: "new", gen: 3, final: true });
  hold.reject(new Error("private"));
  await s.bridge.text.pending;
  assert.deepEqual(s.events.slice(1), [{ type: "sent", id: "new" }]);
  assert.equal(s.bridge.closed, false);
});

test("plain send failures carry the request id and keep the conversation alive outside send-only mode", async t => {
  for (const sendOnly of [true, false]) {
    const hold = Promise.withResolvers();
    const options = { block: hold.promise };
    const s = await fixture(t, { sendOnly }, options);
    s.bridge.receive(text);
    await next();
    hold.reject(new Error("private"));
    await s.bridge.text.pending;
    const event = s.events.at(-1);
    assert.equal(event.type, sendOnly ? "error" : "notice");
    assert.equal(event.id, text.id);
    assert.doesNotMatch(event.message, /private/);
    assert.equal(s.bridge.closed, sendOnly);
    if (!sendOnly) {
      assert.equal(event.failed, true);
      options.block = null;
      s.bridge.receive({ ...text, id: "ok" });
      await s.bridge.text.pending;
      assert.deepEqual(s.events.at(-1), { type: "sent", id: "ok" });
    }
  }
});

test("repeated leave does not duplicate an accepted leave, and close releases a pending acknowledgement", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true, deferLeave: true });
  for (const id of ["one", "two"]) s.client.emit("messageCreate", { ...message, id, content: "!leave" });
  assert.equal(s.leaves.length, 1);
  s.bridge.close();
  assert.equal(s.clock.jobs.size, 0);
  s.clock.advance(20_000);
  assert.equal(s.leaves.length, 1);
  assert.equal(s.connections.length, 1);
});

test("a replayed stop blocks the old tail immediately and duplicate panel events cannot stop a later turn", async t => {
  const options = {}, hold = Promise.withResolvers();
  const s = await fixture(t, {}, options);
  s.bridge.receive({ type: "panel", channel: "3" });
  await s.bridge.text.pending;
  const panel = s.sent[0];
  const click = {
    id: "button", guildId: "1", channelId: "3", user: owner, message: panel.response,
    customId: panel.data.components[0].components[0].custom_id, isMessageComponent: () => true,
    deferUpdate: async () => {},
  };
  s.client.emit("interactionCreate", click);
  await s.bridge.text.pending;
  options.block = hold.promise;
  s.bridge.receive({ ...text, text: "x".repeat(5000), gen: 1, final: true });
  await next();
  s.client.emit("interactionCreate", click);
  assert.equal(s.bridge.text.drafts.size, 1);
  s.client.emit("shardReconnecting");
  s.client.emit("messageCreate", { ...message, content: "！stop" });
  assert.equal(s.bridge.text.drafts.size, 0);
  hold.resolve();
  await s.bridge.text.pending;
  s.client.emit("shardResume");
  assert.equal(s.sent.filter(m => m.data.content.startsWith("x")).length, 1);
  assert.equal(s.events.filter(e => e.type === "interrupt").length, 2);
});

test("degraded voice rejects stale audio once per generation and keeps working text", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true, denied: { 4: ["Connect"] } });
  s.bridge.receive({ type: "stop", gen: 1 });
  s.pcm(1);
  s.pcm(2);
  for (const type of ["end", "pause", "resume"]) s.bridge.receive({ type, gen: 2 });
  assert.equal(s.bridge.closed, false);
  assert.deepEqual(s.events.filter(e => e.type === "drained"),
    [{ type: "drained", gen: 2, ms: 0, uncertain: true, failed: true }]);
  s.bridge.receive(text);
  await s.bridge.text.pending;
  assert.deepEqual(s.events.at(-1), { type: "sent", id: text.id });
});

test("manual leave after a timeout retries OP 4 with a fresh acknowledgement window", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true, deferLeave: true });
  s.bridge.voice.leave();
  s.clock.advance(SETUP_TIMEOUT_MS + 250);
  assert.equal(s.leaves.length, 1);
  s.bridge.voice.leave();
  assert.equal(s.leaves.length, 2);
  s.member(bot.id, null);
  assert.equal(s.bridge.voice.departure, null);
  assert.equal(s.bridge.closed, false);
});

test("a deleted settings message is replaced without disconnecting voice", async t => {
  const s = await fixture(t, { voice: "4" }, { inside: true });
  const panel = { type: "panel", channel: "3", text: "settings" };
  s.bridge.receive(panel);
  await s.bridge.text.pending;
  s.sent[0].response.edit = async () => { throw Object.assign(new Error("gone"), { code: 10008 }); };
  s.bridge.receive(panel);
  await s.bridge.text.pending;
  assert.equal(s.bridge.closed, false);
  assert.equal(s.sent.length, 2);
  assert.equal(s.bridge.voice.current(), s.connections[0]);
});

test("the selected local .env is parsed only for login and never printed or sourced", t => {
  const { botToken } = require(entry);
  const fs = require("node:fs");
  const path = require("node:path");
  const dir = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "bridge-env-"));
  const file = path.join(dir, "语音 配置.env");
  t.after(() => { fs.unlinkSync(file); fs.rmdirSync(dir); });
  const env = { VOICE_DISCORD_TOKEN_FILE: file, VOICE_DISCORD_TOKEN: "ambient-fixture" };
  fs.writeFileSync(file, '\uFEFFDISCORD_TOKEN="chosen-fixture"\nVOICE_TEST_UNRELATED=unrelated');
  const other = process.env.VOICE_TEST_UNRELATED;
  assert.equal(botToken(env), "chosen-fixture");
  assert.equal(process.env.VOICE_TEST_UNRELATED, other);
  assert.equal(botToken({ VOICE_DISCORD_TOKEN: "env-only" }), "env-only");
  fs.writeFileSync(file, "DISCORD_TOKEN=old\nVOICE_DISCORD_TOKEN=preferred\n");
  assert.equal(botToken(env), "preferred");
  fs.writeFileSync(file, "UNRELATED=private-fixture\n");
  const events = [];
  const bridge = new Bridge({
    emit: event => events.push(event), token: () => botToken(env),
    clientFor: () => assert.fail("a missing file key must not fall back to an ambient account"),
  });
  bridge.receive(connect);
  assert.equal(events[0].type, "error");
  assert.match(events[0].message, /\.env/);
  assert.doesNotMatch(JSON.stringify(events), /private-fixture|ambient-fixture|bridge-env-/);
});

test("the first page of a configured panel exposes profiles, effort, model, quick switches and scope", async t => {
  const s = await fixture(t);
  const scope = { profile: "work", provider: "codex", revision: 903 };
  const config = {
    type: "panel", channel: "3", scope, text: "工作", barge: true,
    profiles: ["main", "work"], labels: { main: "聊天", work: "工作" },
    models: Array.from({ length: 55 }, (_, i) => "model-" + i),
    presets: ["quick", "full", "test", "another"], presetLabels: { quick: "快速" },
    providers: ["codex", "agy", "claude"], asr: ["one", "two"], efforts: ["low", "medium", "high"],
    selected: { profiles: "work", models: "model-1", efforts: "medium", providers: "codex", asr: "one" },
  };
  s.bridge.receive(config);
  await s.bridge.text.pending;
  const menu = () => s.sent.at(-1).data.components;
  const items = () => menu().flatMap(r => r.components);
  const title = label => items().find(c => c.label === label);
  assert.equal(menu().length, 5);
  assert.equal(menu()[3].components.length, 5);
  assert.equal(menu()[4].components.length, 5);
  assert.equal(title("codex · 沿用设置"), undefined);
  assert.ok(title("agy · 沿用设置") && title("快速") && title("识别 → two"));
  assert.deepEqual(items().filter(c => c.options).map(c => c.options.find(o => o.default).label),
    ["工作", "model-1", "medium"]);
  assert.doesNotMatch(JSON.stringify(s.sent[0].data), /"scope"|revision/);
  let id = 1;
  async function click(component, values = []) {
    s.client.emit("interactionCreate", {
      id: "preset-" + id++, guildId: "1", channelId: "3", user: owner, message: s.sent[0].response,
      customId: component.custom_id, isMessageComponent: () => true, values, deferUpdate: async () => {},
    });
    await next();
    await s.bridge.text.pending;
  }
  await click(title("快速"));
  assert.deepEqual(s.events.at(-1).scope, scope);
  assert.equal(s.events.at(-1).text, "!preset quick");
  await click(items().find(c => c.placeholder === "思考"), ["2"]);
  assert.equal(s.events.at(-1).text, "!effort high");
  assert.deepEqual(s.events.at(-1).scope, scope);
  await click(title("更多 ›"));
  assert.ok(title("停止") && title("刷新") && title("下一页"));
  await click(title("下一页"));
  await click(items().find(c => c.placeholder === "快捷档位"), ["3"]);
  assert.equal(s.events.at(-1).text, "!preset another");
  assert.deepEqual(s.events.at(-1).scope, scope);
  s.client.emit("messageCreate", { ...message, id: "typed-1", content: "!effort low", scope });
  assert.equal(s.events.at(-1).text, "!effort low");
  assert.equal(s.events.at(-1).scope, undefined);
});

const bound = (purpose, edit = {}) => ({
  ...text, id: "a".repeat(32), ...(purpose === "reply" && { gen: 1, final: true }),
  confirm: {
    request_id: "a".repeat(32), purpose, nonce: "e".repeat(24),
    target: { guild_id: "1", user_id: "2", channel_id: "3" },
  }, ...edit,
});

test("only the selected audience receives one authorized notice and the actual message ID", async t => {
  const s = await fixture(t, { grants: { initiative: ["3"] } }, { receipts: true });
  const notice = bound("initiative");
  s.bridge.receive(notice);
  await next();
  assert.equal(s.sent.length, 1);
  assert.equal(s.sent[0].data.content, "<@2> Hello");
  assert.deepEqual(s.sent[0].data.allowedMentions, { parse: [], users: ["2"], repliedUser: false });
  assert.equal(s.sent[0].data.enforceNonce, true);
  assert.equal(s.sent[0].data.nonce, notice.confirm.nonce);
  const receipt = s.events.find(e => e.type === "sent");
  assert.equal(receipt.request_id, notice.id);
  assert.equal(receipt.message_id, s.sent[0].response.id);
  assert.deepEqual(receipt.target, notice.confirm.target);
  s.bridge.receive(notice);
  s.bridge.receive(bound("reminder"));
  await next();
  assert.equal(s.sent.length, 1);
  assert.equal(s.events.filter(e => e.type === "sent").length, 1);
  s.client.emit("messageCreate", { ...message, reference: { messageId: receipt.message_id } });
  assert.equal(s.events.at(-1).reply_id, receipt.message_id);
});

test("a text reply only confirms after the final edit and every subsequent chunk succeeded", async t => {
  for (const failEdit of [false, true]) {
    const s = await fixture(t, {}, { receipts: true, failEdit });
    s.bridge.receive({ ...text, gen: 1, final: false });
    await next();
    s.bridge.receive(bound("reply", { text: "a".repeat(2200) }));
    await next();
    const receipt = s.events.find(e => e.request_id);
    if (failEdit) {
      assert.equal(receipt, undefined);
      assert.equal(s.events.at(-1).failed, true);
    } else {
      assert.deepEqual(receipt.message_ids, [s.sent[0].response.id, s.sent[2].response.id]);
      assert.deepEqual(receipt.spans, [[0, 2000], [2000, 200]]);
      assert.equal(receipt.gen, 1);
    }
  }
});

test("notice queue rechecks binding, interaction, cancellation and gateway after a slow earlier edit", async t => {
  for (const action of ["new message", "cancel", "resume", "expired", "revoke and restore"]) {
    let release;
    const s = await fixture(t, { grants: { initiative: ["3"] } },
      { receipts: true, block: new Promise(resolve => { release = resolve; }) });
    s.bridge.receive(text);
    await next();
    const item = bound("initiative");
    s.bridge.receive(item);
    if (action === "new message") s.client.emit("messageCreate", message);
    if (action === "cancel") s.bridge.receive({ type: "cancel_notice", id: item.id });
    if (action === "resume") {
      s.client.emit("shardReconnecting", 0);
      s.client.emit("shardResume", 0);
    }
    if (action === "expired") s.clock.advance(10_001);
    if (action === "revoke and restore") {
      s.bridge.receive({ type: "grants", grants: {} });
      s.bridge.receive({ type: "grants", grants: { initiative: ["3"] } });
      assert.equal(s.bridge.closed, false);
    }
    release();
    await next();
    assert.equal(s.sent.length, 1, action);
    assert.equal(s.events.filter(e => e.request_id).length, 0);
  }
});

test("a caller cannot substitute a different user, guild, channel, request, or grant", async t => {
  const s = await fixture(t, { channels: ["3", "7"], grants: { reminder: ["3"] } }, { receipts: true });
  for (const key of ["guild_id", "user_id", "channel_id"]) {
    const item = bound("reminder");
    item.confirm.target[key] = "7";
    s.bridge.receive(item);
  }
  s.bridge.receive(bound("reminder", { id: "b".repeat(32) }));
  const item = bound("reminder", { channel: "7" });
  item.confirm.target.channel_id = "7";
  s.bridge.receive(item);
  await next();
  assert.equal(s.sent.length, 0);
  assert.equal(s.events.filter(e => e.failed).length, 5);
});

test("forwarded material never becomes a native action or a verified reply", async t => {
  const s = await fixture(t);
  for (const content of ["!stop", "!join", "!new"]) {
    s.client.emit("messageCreate", { ...message, content, id: content, reference: { type: 1, messageId: "123" } });
    assert.deepEqual(s.events.at(-1), { type: "text", channel: "3", id: content, text: content, forwarded: true });
  }
  assert.equal(s.sent.length, 0);
});

test("quote spans count Unicode characters and preserve the real line split", async t => {
  const s = await fixture(t, {}, { receipts: true });
  const a = "🌊".repeat(820) + "\n", b = "海".repeat(500);
  s.bridge.receive(bound("reply", { text: a + b }));
  await next();
  const receipt = s.events.find(e => e.request_id);
  assert.deepEqual(receipt.spans, [[0, 821], [821, 500]]);
  assert.deepEqual(s.sent.map(item => item.data.content), [a, b]);
});

test("the native status card shows the active voice modes and survives loss of embed permission", async t => {
  const denied = { "3": [] };
  const s = await fixture(t, {}, { denied });
  const data = {
    type: "panel", channel: "3", text: "阅读 · Codex · model · high", barge: true, outdoor: true,
    profiles: ["home", "reading"], labels: { home: "闲聊", reading: "阅读" },
    selected: { profiles: "reading", models: "model", efforts: "high", providers: "codex", asr: "otter" },
    providers: ["codex", "agy", "claude"], efforts: ["low", "medium", "high"], models: ["model"],
    state: { agent: "cli", voice: true, muted: false, listening: false, synthesizer: "示例音色",
      shared: true, asrLabel: "本地识别", outdoor: { phase: "hot", remaining_ms: 10201 } }
  };
  s.bridge.receive(data);
  await s.bridge.text.pending;
  const card = s.sent[0].data;
  assert.equal(card.embeds.length, 1);
  assert.match(card.embeds[0].title, /Voice 控制面板/);
  assert.match(card.embeds[0].footer.text, /共用后端和模型/);
  const values = Object.fromEntries(card.embeds[0].fields.map(f => [f.name, f.value]));
  assert.equal(values["对话频道"], "阅读");
  assert.equal(values["思考等级"], "high");
  assert.equal(values["语音合成"], "示例音色");
  assert.match(values["户外模式"], /11 秒/);
  assert.match(values["提醒"], /尚未就绪/);
  denied["3"].push("EmbedLinks");
  s.bridge.receive(data);
  await s.bridge.text.pending;
  const fallback = s.sent.at(-1).data;
  assert.deepEqual(fallback.embeds, []);
  assert.ok(fallback.content.includes(data.text));
  assert.deepEqual(fallback.components.map(r => r.components.length), card.components.map(r => r.components.length));
  assert.equal(s.bridge.closed, false);
});
