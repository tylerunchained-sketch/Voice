"use strict";
// One SDK instance and one C2C audience per private Voice pipe. Never relay SDK
// errors, gateway URLs, access tokens, pairing text or unfiltered events.
const readline = require("node:readline");
const { Buffer } = require("node:buffer");

const validId = id => typeof id === "string" && /^[A-Za-z0-9_-]{1,256}$/.test(id);
const messageId = id => typeof id === "string" && /^[!-~]{1,256}$/.test(id);
const API = "https://api.bot.qq.com";
const WINDOW = 3600000;
const MAX_AUDIO = 8 * 1024 * 1024;

function remember(map, key, value) {
  map.set(key, value);
  if (map.size > 4096) map.delete(map.keys().next().value);
}

async function download(raw) {
  const url = new URL(raw.startsWith("//") ? "https:" + raw : raw);
  if (url.protocol !== "https:" || url.username || url.password || url.port ||
      !/\.(qq\.com(\.cn)?|qpic\.cn|gtimg\.cn)$/.test(url.hostname)) throw Error();
  const response = await fetch(url, { redirect: "error", signal: AbortSignal.timeout(12000) });
  if (!response.ok || Number(response.headers.get("content-length")) > MAX_AUDIO) throw Error();
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > MAX_AUDIO) throw Error();
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

// Match the Python PCM reader before accepting the conversion URL. A RIFF
// prefix alone must not suppress a usable original SILK attachment.
function pcmWave(data) {
  const end = data.readUInt32LE(4) + 8;
  if (end > data.length || data.toString("latin1", 8, 12) !== "WAVE") return false;
  let rate, stride;
  for (let p = 12, chunks = 0; p + 8 <= end && ++chunks <= 1024;) {
    const tag = data.toString("latin1", p, p + 4), size = data.readUInt32LE(p + 4);
    p += 8;
    if (size > end - p) return false;
    if (tag === "fmt ") {
      if (size < 16 || rate) return false;
      const format = data.readUInt16LE(p);
      if (format !== 1 && !(format === 0xfffe && size >= 40 &&
          data.toString("hex", p + 24, p + 40) === "0100000000001000800000aa00389b71")) return false;
      rate = data.readUInt32LE(p + 4);
      stride = 2 * data.readUInt16LE(p + 2);
      if (![2, 4].includes(stride) || data.readUInt16LE(p + 14) !== 16 ||
          ![8000,12000,16000,22050,24000,32000,44100,48000].includes(rate)) return false;
    } else if (tag === "data") {
      return !!rate && size > 0 && size % stride === 0 && size <= rate * stride * 60;
    }
    p += size + (size & 1);
  }
  return false;
}

const silkHeader = Buffer.from("\x02#!SILK_V3");
async function decodeSilk(data) {
  const header = data[0] === 2 ? silkHeader : silkHeader.subarray(1);
  if (!data.subarray(0, header.length).equals(header)) throw Error();
  const packets = [], audible = [];
  let offset = header.length, frames = 0;
  while (offset < data.length) {
    const length = data.readInt16LE(offset);
    offset += 2;
    if (length === -1 && offset === data.length) break;
    if (++frames > 3000) throw Error();
    if (length === 0) continue; // DTX occupies one 20 ms slot, not an encoded payload.
    // The range decoder reads four initial bytes and supports MAX_ARITHM_BYTES.
    if (length < 4 || length > 1024 || offset + length > data.length) throw Error();
    packets.push(data.subarray(offset - 2, offset + length));
    audible.push(frames - 1);
    offset += length;
  }
  if (!packets.length) throw Error();
  // silk-wasm 3.7.1 preloads two packets. Keep empty packets out of its
  // decoder, terminate explicitly, and restore silence in bounded PCM.
  const count = packets.length;
  if (count === 1) packets.push(packets[0]);
  const silk = await import("silk-wasm");
  // The binding reads a final length before checking EOF. Supply a zero
  // guard explicitly, matching the SDK's output (a -1 changes the last 40 ms).
  const packed = Buffer.concat([silkHeader, ...packets, Buffer.alloc(2)]);
  const { data: pcm } = await silk.decode(packed, 16000);
  if (!pcm.length || pcm.length > 32000 * 60) throw Error();
  if (count === frames && count > 1) return Buffer.from(pcm);
  const bytes = 640; // 20 ms at 16 kHz, mono s16le
  if (pcm.length !== packets.length * bytes) throw Error();
  const result = Buffer.alloc(frames * bytes);
  audible.forEach((slot, i) => result.set(pcm.subarray(i * bytes, (i + 1) * bytes), slot * bytes));
  return result;
}

async function voice(attachment, get) {
  for (const url of new Set([attachment.voice_wav_url, attachment.url])) {
    if (!url) continue;
    try {
      let data = await get(url);
      if (data.toString("ascii", 0, 6) === "#!AMR\n") data = data.subarray(6);
      if (data.toString("latin1", 0, 4) === "RIFF") {
        if (pcmWave(data)) return { wav: data.toString("base64") };
        continue;
      }
      return { pcm: (await decodeSilk(data)).toString("base64") };
    } catch { /* Try the other platform-provided representation. */ }
  }
  throw Error();
}

class Session {
  constructor(bot, config, emit, get = download) {
    this.bot = bot;
    this.config = config;
    this.emit = emit;
    this.get = get;
    this.refs = new Map();
    this.inbound = new Map();
    this.pending = new Map();
    this.replay = [];
    this.queue = Promise.resolve();
    this.queued = 0;
    this.epoch = 0;
    this.online = false;
    const ready = () => {
      this.online = true;
      emit({ type: "ready" });
      for (const msg of this.replay.splice(0)) this.receive(msg);
      this.activity();
    };
    bot.on("ready", ready);
    bot.on("resumed", ready);
    bot.on("disconnected", () => {
      this.online = false;
      this.recovering = true;
      emit({ type: "offline" });
    });
    bot.on("rawEvent", ({ eventType, data }) => {
      if (!config.user || (data?.openid ?? data?.user_openid) !== config.user) return;
      if (eventType === "FRIEND_DEL") {
        this.online = false;
        this.pending.clear();
        emit({ type: "closed" });
      } else if (eventType === "C2C_MSG_REJECT" || eventType === "C2C_MSG_RECEIVE") {
        this.pushBlocked = eventType === "C2C_MSG_REJECT";
        if (this.pushBlocked) emit({ type: "blocked" });
      }
    });
    bot.on("message", (_, msg) => this.receive(msg));
  }

  activity(token) {
    if (this.config.lifecycle) this.emit({
      type: "_activity", token, online: this.online,
      busy: !!(this.queued || this.replay.length || this.pending.size),
    });
  }

  receive(msg) {
    const { user, code, audio } = this.config;
    const id = msg.messageId, sender = msg.raw?.author?.user_openid;
    if (msg.rawEventType !== "C2C_MESSAGE_CREATE" || msg.kind !== "c2c" ||
        !validId(sender) || sender !== msg.author.id || msg.raw.author.bot || msg.author.isBot ||
        msg.raw.group_openid || msg.raw.guild_id || msg.raw.author.is_bot ||
        !messageId(id) || this.inbound.has(id)) return;
    const text = typeof msg.content === "string" ? msg.content.trim() : "";
    const files = msg.attachments || [];
    if (!Array.isArray(files)) return;
    // The SDK also exposes msgElements on ordinary events. Only consume
    // top-level attachments, never the nested elements of a quoted message.
    const quoted = msg.refMsgIdx || msg.msgType === 103 || msg.raw.message_reference ||
      (Array.isArray(msg.messageScene?.ext) && msg.messageScene.ext.some(
        item => typeof item === "string" && /^(refMsgIdx:|ref_msg_idx=)/.test(item)));
    const forwarded = Boolean(msg.raw.forwarded || msg.raw.forward_id || msg.raw.message_snapshots ||
                              msg.raw.forward_messages || msg.raw.message_reference?.forward);
    if (code) {
      if (this.online && !quoted && !msg.msgElements?.length && !forwarded && !files.length && text === code) {
        this.emit({ type: "paired", user: sender });
      }
      return;
    }
    if (sender !== user || /^Voice-[a-f\d]{16}$/i.test(text)) return;
    const stop = !this.config.receiveOnly && !files.length && !forwarded && /^[!！]stop$/i.test(text);
    if (!this.online) {
      // DISPATCH can precede RESUMED. Never queue an authenticated stop behind
      // replayed messages, even if the backlog is full.
      if (!this.recovering) return;
      if (!stop) {
        if (this.replay.length < 32) this.replay.push(msg);
        else this.emit({ type: "busy" });
        return;
      }
      for (const stale of this.replay.splice(0)) remember(this.inbound, stale.messageId, null);
    }
    const anchor = { time: Math.min(Date.now(), Date.parse(msg.timestamp) || Date.now()), count: 0 };
    remember(this.inbound, id, anchor);
    const reply_id = this.refs.get(msg.refMsgIdx);
    // A slow attachment must not hold !stop or start a new turn after it.
    if (stop) {
      this.epoch++;
      this.queue = Promise.resolve();
      return this.emit({ type: "text", id, text, forwarded, reply_id, stop: true });
    }
    const epoch = this.epoch;
    if (this.queued >= 32) return this.emit({ type: "busy" });
    const deliver = async () => {
      if (epoch !== this.epoch) return;
      if (!files.length && text) {
        this.emit({ type: "text", id, text, forwarded, reply_id });
        return;
      }
      if (!audio || quoted || forwarded || files.length !== 1) throw Error();
      const file = files[0];
      if (!file.voice_wav_url && !/^(audio\/|voice|silk)/i.test(file.content_type)
          && !/\.(amr|silk|slk|slac)$/i.test(file.filename)) throw Error();
      const clip = await voice(file, this.get).catch(() => null);
      if (!clip) {
        if (epoch === this.epoch) this.emit({ type: "bad_audio" });
        return;
      }
      if (epoch === this.epoch) this.emit({ type: "clip", id, ...clip });
    };
    if (++this.queued === 1) this.activity();
    this.queue = this.queue.then(deliver).catch(() => this.emit({ type: "unsupported" }))
      .finally(() => { if (--this.queued === 0) this.activity(); });
  }

  async handle(req) {
    if (this.config.lifecycle && req.type === "_idle_check") return this.activity(req.token);
    if (req.type === "cancel") {
      this.pending.delete(req.key);
      this.activity();
      return;
    }
    const { user, code, audio, receiveOnly } = this.config;
    const key = req.key;
    const active = () => this.online && this.pending.get(key) === req;
    this.pending.set(key, req);
    this.activity();
    try {
      if (!active() || receiveOnly || code || !validId(user) || req.user !== user ||
          (req.push && this.pushBlocked)) throw Error();
      const target = { scope: "c2c", targetId: user };
      const entry = this.inbound.get(req.anchor);
      let extra;
      if (!req.push) {
        if (!entry || Date.now() - entry.time >= WINDOW || entry.count >= 4) throw Error();
        target.msgId = req.anchor;
        extra = { msg_seq: ++entry.count };
      }
      let receipt;
      if (req.type === "voice" && audio && !req.push) {
        const silk = await import("silk-wasm");
        const pcm = Buffer.from(req.pcm, "base64");
        if (!pcm.length || pcm.length > 48000 * 60 || pcm.length % 2) throw Error();
        const encoded = await silk.encode(pcm, 24000);
        if (!active() || !encoded.data.length) throw Error();
        const upload = await this.bot.uploadMedia({
          target, fileType: 3, fileData: Buffer.from(encoded.data).toString("base64"), srvSendMsg: false,
        });
        if (!active() || !upload.file_info) throw Error();
        receipt = await this.bot.send({ target, media: { file_info: upload.file_info }, extra });
      } else if (req.type === "text" && req.text) {
        receipt = req.push ? await this.bot.sendText(target, req.text)
                           : await this.bot.send({ target, content: req.text, extra });
      } else throw Error();
      if (!active() || !messageId(receipt?.id) || receipt.code || receipt.err_code) throw Error();
      const ref = receipt.ext_info?.ref_idx;
      if (typeof ref === "string" && ref) remember(this.refs, ref, receipt.id);
      this.emit({ type: "receipt", key, id: receipt.id });
    } catch {
      this.emit({ type: "failed", key });
    } finally {
      this.pending.delete(key);
      this.activity();
    }
  }
}

async function run(options = { baseUrl: API, tokenBaseUrl: API }, get = download) {
  // Tests supply loopback endpoints in-process. No endpoint or code paths from the pipe.
  const { QQBot } = await import("@tencent-connect/qqbot-nodejs");
  const emit = event => process.stdout.write(JSON.stringify(event) + "\n");
  const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  let session;
  for await (const line of lines) {
    const req = JSON.parse(line);
    if (!session) {
      if (req.type !== "connect" || !req.appSecret || !/^[1-9]\d{0,19}$/.test(req.appId) ||
          !(req.code ? /^Voice-[a-f\d]{16}$/i.test(req.code) : validId(req.user))) throw Error();
      const bot = new QQBot({ ...options, appId: req.appId, appSecret: req.appSecret, intents: 1 << 25 });
      delete req.appSecret;
      session = new Session(bot, req, emit, get);
      if (req.sendOnly) {
        await bot.api.getToken();
        session.online = true;
        emit({ type: "ready" });
      } else {
        bot.start().then(() => emit({ type: "closed" }), () => emit({ type: "closed" }));
      }
    } else {
      void session.handle(req);
    }
  }
  if (session) await session.bot.stop();
}

if (require.main === module) run().catch(() => process.exit(1));
module.exports = { run, Session, voice, download };
