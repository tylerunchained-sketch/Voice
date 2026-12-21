"use strict";

const { Playback, mono16k, codec, CLOCK } = require("./audio.cjs");
const SETUP_TIMEOUT_MS = 15_000;
const MUTE_MS = 200;

// The SDK manages transport and DAVE. Keep one subscription for one user,
// and invalidate it immediately if either participant moves or the link drops.
class VoiceLink {
  constructor({ guild, userId, botId, voiceId, barge, sdk, emit, clock = CLOCK, makeCodec = codec, canSpeak = true }) {
    Object.assign(this, { guild, userId, botId, voiceId, barge, sdk, emit, clock, makeCodec, canSpeak });
    this.conn = null;
    this.input = null;
    this.epoch = 0;
    this.entered = -1;
    this.requested = this.offline = false;
    this.departure = null;
    this.playback = new Playback({ emit, connection: () => this.canSpeak ? this.current() : null, clock, makeCodec });
  }

  isHere(id) {
    const state = this.guild.voiceStates.cache.get(id);
    return state?.channelId === this.voiceId && (id === this.botId || !state.member?.user?.bot);
  }

  current() {
    const conn = this.conn;
    if (!conn || conn.state.status !== this.sdk.VoiceConnectionStatus.Ready ||
        !this.isHere(this.userId) || !this.isHere(this.botId) || !conn.voicePrivacyCode) return null;
    return conn;
  }

  join() {
    if (!this.isHere(this.userId)) return false;
    this.requested = true;
    if (this.offline) return true;
    if (this.departure) {
      if (!this.departure.timer) {
        this.departure.until = this.clock.now() + SETUP_TIMEOUT_MS;
        this.flushDeparture();
      }
      return true;
    }
    if (this.conn) return true;
    try {
      this.epoch++;
      const conn = this.conn = this.sdk.joinVoiceChannel({
        guildId: this.guild.id, channelId: this.voiceId, adapterCreator: this.guild.voiceAdapterCreator,
        selfDeaf: false, selfMute: !this.canSpeak, daveEncryption: true,
      });
      this.waitingSince = this.clock.now();
      conn.on("stateChange", () => { if (this.conn === conn) this.check(); });
      conn.on("error", () => {
        if (this.conn === conn) this.leave("Discord 语音连接出错，请重新加入所选频道。");
      });
      this.check();
      return !!this.conn;
    } catch {
      this.leave("无法加入 Discord 语音频道，请检查连接和说话权限。");
      return false;
    }
  }

  check() {
    this.clock.cancel(this.watcher);
    const conn = this.conn;
    if (!conn) return;
    if (!this.isHere(this.userId) || conn.state.status === this.sdk.VoiceConnectionStatus.Destroyed) {
      this.leave();
      return;
    }
    try {
      if (this.current()) {
        this.entered = this.epoch;
        // The SDK removes a destroyed receiver subscription on the next
        // stream close event. A synchronous recovery must not reuse it.
        if (!this.input && !conn.receiver.subscriptions.get(this.userId)?.destroyed) this.attach(conn);
      } else {
        if (this.input) {
          this.waitingSince = this.clock.now();
          this.detach();
          this.emit({ type: "voice", active: false, message: "Discord 语音暂时中断，正在等待重新连接。" });
        }
        if (this.clock.now() - this.waitingSince >= SETUP_TIMEOUT_MS) {
          this.leave("Discord 语音或 DAVE 加密会话未就绪，请重新加入所选频道。");
          return;
        }
      }
      // DAVE can transition after the SDK's Ready event, with no status change.
      this.watcher = this.clock.after(120, () => { if (this.conn === conn) this.check(); });
    } catch {
      this.leave("无法接收 Discord 音频，请检查语音组件后重新加入。");
    }
  }

  attach(conn) {
    const stream = conn.receiver.subscribe(this.userId, {
      end: { behavior: this.sdk.EndBehaviorType.Manual },
    });
    const input = this.input = { stream, decoder: null };
    const failed = () => {
      if (this.input === input) this.leave("Discord 语音解码中断，请重新加入所选频道。");
    };
    stream.on("error", failed);
    stream.once("close", failed);
    input.decoder = this.makeCodec();
    stream.on("data", (packet) => {
      if (this.input !== input || this.current() !== conn) return;
      try {
        // Keep the Opus decoder history continuous even if echo suppression
        // currently prevents the speech recognizer from hearing these samples.
        const pcm = input.decoder.decode(packet);
        if (!this.playback.canHear(this.barge)) return;
        const audio = mono16k(pcm);
        if (audio.length) this.emit({ type: "audio", pcm: audio.toString("base64") });
      } catch {
        // A malformed Opus packet must not eject a healthy voice connection.
        // Restart its decoder, leaving playback and the DAVE session in place.
        try {
          const old = input.decoder;
          input.decoder = null;
          old?.delete();
          input.decoder = this.makeCodec();
          if (input.lastWarning == null || this.clock.now() - input.lastWarning >= 5000) {
            input.lastWarning = this.clock.now();
            this.emit({ type: "notice", message: "已跳过损坏的 Discord 语音包，继续接收。" });
          }
        } catch {
          failed();
        }
      }
    });
    this.emit({ type: "voice", active: true, canSpeak: this.canSpeak, message: "已接入 Discord 语音频道。" });
  }

  detach() {
    this.clock.cancel(this.mute);
    const input = this.input;
    this.input = null;
    if (input) {
      input.stream.destroy();
      input.decoder?.delete();
    }
    this.playback.disconnect();
  }

  // A reconnecting shard rejects OP 4, but VoiceConnection.destroy() does
  // not report that failure. Retire the SDK connection locally, then issue
  // the leave on a ready adapter, even if the owner has already gone away.
  suspend() {
    const follow = this.requested || !this.isHere(this.userId);
    this.offline = true;
    this.leave("Discord 连接暂时中断，已停止当前语音。");
    this.requested = follow;
  }

  resume(guild) {
    this.guild = guild;
    this.offline = false;
    if (this.departure) {
      this.departure.until = this.clock.now() + SETUP_TIMEOUT_MS;
      this.flushDeparture();
    } else if (this.requested) this.join();
  }

  finishDeparture() {
    this.clock.cancel(this.departure?.timer);
    this.departure = null;
    if (this.requested && !this.offline) this.join();
  }

  flushDeparture() {
    const pending = this.departure;
    if (!pending || this.offline) return;
    const occupied = () => this.guild.voiceStates.cache.get(this.botId)?.channelId;
    if (!pending.sent) {
      let adapter;
      pending.sending = true;
      try {
        // The previous connection is already destroyed. Release this temporary
        // adapter before allowing a new join to install one for the same guild.
        adapter = this.guild.voiceAdapterCreator({
          onVoiceStateUpdate() {}, onVoiceServerUpdate() {}, destroy() {},
        });
        pending.sent = adapter.sendPayload({
          op: 4, d: { guild_id: this.guild.id, channel_id: null, self_deaf: false, self_mute: false },
        });
      } catch {
        pending.sent = false;
      } finally {
        adapter?.destroy();
        pending.sending = false;
      }
    }
    if (this.departure !== pending) return;
    if (pending.sent && !occupied()) return this.finishDeparture();
    if (this.clock.now() >= pending.until) {
      pending.timer = null;
      pending.sent = false;
      this.emit({ type: "voice", active: false, message: "Discord 尚未确认退出语音，请用 !join 或重新进入频道重试。" });
      return;
    }
    pending.timer = this.clock.after(120, () => {
      if (this.departure === pending) this.flushDeparture();
    });
  }

  leave(message, notify = true) {
    const conn = this.conn;
    this.conn = null;
    this.requested = false;
    this.clock.cancel(this.watcher);
    this.detach();
    const needLeave = conn && (this.offline || this.guild.voiceStates.cache.get(this.botId)?.channelId ||
      this.entered !== this.epoch);
    if (conn && conn.state.status !== this.sdk.VoiceConnectionStatus.Destroyed) {
      try { conn.destroy(false); } catch { /* the gateway may have already closed */ }
    }
    if (needLeave || (this.departure && (this.offline || !this.departure.timer))) {
      this.clock.cancel(this.departure?.timer);
      this.departure = { until: this.clock.now() + SETUP_TIMEOUT_MS, sent: false };
      if (!this.offline) this.flushDeparture();
    }
    if (!notify) {
      this.clock.cancel(this.departure?.timer);
      this.departure = null;
    }
    if (notify && (conn || message)) {
      this.emit({ type: "voice", active: false, message: message || "已退出 Discord 语音频道。" });
    }
  }

  stateChanged(before, after) {
    if (after.guild.id !== this.guild.id) return;
    if (after.id === this.botId) {
      if (this.departure) {
        if (this.departure.sent && !this.departure.sending && !after.channelId) this.finishDeparture();
      } else if (this.conn && after.channelId === this.voiceId) {
        this.entered = this.epoch;
        this.check();
      } else if (this.conn && (after.channelId || this.entered === this.epoch)) {
        // A null state from the previous leave can arrive while the new
        // connection is still signalling. Only an entered epoch can be kicked.
        this.leave();
      }
      return;
    }
    if (after.id !== this.userId) return;
    if (after.channelId !== this.voiceId) {
      this.leave();
    } else if (before.channelId !== this.voiceId) {
      this.join();
    } else if (before.selfMute !== after.selfMute) {
      this.clock.cancel(this.mute);
      const input = this.input;
      if (!input || before.selfMute !== false || after.selfMute !== true) return;
      this.mute = this.clock.after(MUTE_MS, () => {
        if (this.input === input && this.current() && this.guild.voiceStates.cache.get(this.userId)?.selfMute) {
          this.emit({ type: "commit" });
        }
      });
    }
  }
}

module.exports = { VoiceLink, SETUP_TIMEOUT_MS, MUTE_MS };
