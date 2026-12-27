"use strict";

const { Playback, mono16k, codec, CLOCK } = require("./audio.cjs");
const SETUP_TIMEOUT_MS = 15_000;
const MUTE_MS = 200;

// The SDK manages transport and DAVE. Keep one subscription for one user,
// and invalidate it immediately if either participant moves or the link drops.
class VoiceLink {
  constructor({ guild, userId, botId, voiceId, barge, sdk, emit, getAccess, clock = CLOCK, makeCodec = codec }) {
    Object.assign(this, { guild, userId, botId, voiceId, barge, sdk, emit, clock, makeCodec, getAccess });
    this.conn = null;
    this.input = null;
    this.epoch = 0;
    this.entered = -1;
    this.requested = this.offline = this.recovering = false;
    this.departure = null;
    this.canSpeak = false;
    // A packet can be due before the next connection check. Keep the
    // playback guard side-effect free, including during disconnect cleanup.
    this.playback = new Playback({ emit, clock, makeCodec, connection: () =>
      this.input && this.canSpeak && this.getAccess(this.guild)?.canSpeak ? this.current() : null });
  }

  refreshAccess() {
    const access = this.getAccess(this.guild);
    if (!access) {
      this.canSpeak = false;
      this.leave("无法核实语音频道的查看和连接权限，已退出语音。请检查权限后用 !join 重试。",
        true, "permission_lost");
      return false;
    }
    // A self-muted connection remains listen-only until a new join.
    const canSpeak = access.canSpeak && !this.conn?.joinConfig?.selfMute;
    if (this.canSpeak !== canSpeak) {
      this.canSpeak = canSpeak;
      if (!canSpeak) this.playback.disconnect();
      if (this.input && this.current()) this.reportReady();
    }
    return true;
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

  transportDetail(conn) {
    if (!conn) return "no_conn";
    if (!this.isHere(this.botId)) return "bot_missing";
    if (conn.receiver?.subscriptions?.get(this.userId)?.destroyed) return "sub_destroyed";
    const raw = conn.state?.status;
    const status = typeof raw === "string" && /^[a-z_]{1,20}$/i.test(raw) ? raw : "unknown";
    if (status === this.sdk.VoiceConnectionStatus.Ready && !conn.voicePrivacyCode) return "ready:no_dave";
    if (Number.isInteger(conn.state?.closeCode)) return `${status}:${conn.state.closeCode}`;
    return status;
  }

  join() {
    if (!this.isHere(this.userId)) return false;
    this.requested = true;
    if (this.offline) return true;
    if (!this.refreshAccess()) return false;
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
      this.receiverFailures = [];
      this.retryAt = 0;
      this.rejoined = false;
      this.wasReceiving = false;
      conn.on("stateChange", () => { if (this.conn === conn) this.check(); });
      conn.on("error", (error) => {
        if (this.conn !== conn) return;
        // SDK errors are advisory. Its state machine can still resume the
        // transport. Destroying it here forces an otherwise unnecessary OP 4.
        const rawCode = error?.code;
        const code = Number.isInteger(rawCode) ? String(rawCode) :
          (typeof rawCode === "string" && /^[A-Z0-9_-]{1,24}$/i.test(rawCode) ? rawCode : undefined);
        this.emit({
          type: "notice", voiceReason: "sdk_error",
          ...(code && { voiceDetail: code }),
          message: "Discord 语音连接异常，正在检查连接。",
        });
        this.check();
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
      this.leave(undefined, true, this.isHere(this.userId) ? "destroyed" : "owner_left");
      return;
    }
    if (!this.refreshAccess()) return;
    try {
      // The SDK normally removes a destroyed subscription on close. Until
      // then keep the same recovery deadline even if the transport is Ready.
      if (this.current() && !conn.receiver.subscriptions.get(this.userId)?.destroyed) {
        this.entered = this.epoch;
        if (!this.input && this.clock.now() >= this.retryAt) this.attach(conn);
      } else {
        if (this.input) {
          const detail = this.transportDetail(conn);
          this.waitingSince = this.clock.now();
          this.detach();
          this.rejoined = false;
          this.emit({ type: "voice", active: false, voiceReason: "transport_lost",
            voiceDetail: detail,
            message: "Discord 语音暂时中断，正在等待重新连接。" });
        }
        // Retry a stalled transport only while Discord still shows BOTH
        // participants in the original channel. Never counteract a removal.
        if (!this.rejoined && this.entered === this.epoch && this.isHere(this.botId) &&
            this.clock.now() - this.waitingSince >= 3000 &&
            conn.state.status === this.sdk.VoiceConnectionStatus.Disconnected && conn.state.closeCode !== 4014) {
          this.rejoined = true;
          this.emit({ type: "notice", voiceReason: "transport_retry",
            voiceDetail: this.transportDetail(conn),
            message: "正在恢复 Discord 语音连接。" });
          conn.rejoin({ channelId: this.voiceId, selfMute: !this.canSpeak });
          // rejoin can synchronously emit stateChange and install a watcher.
          if (this.conn !== conn || this.current()) return;
          this.clock.cancel(this.watcher);
        }
        if (this.clock.now() - this.waitingSince >= SETUP_TIMEOUT_MS) {
          // A stalled signalling/DAVE session can outlive the transport retry.
          // A fresh link must actually receive before it earns another restart.
          const detail = this.transportDetail(conn);
          if (this.wasReceiving && this.isHere(this.botId) && conn.state.closeCode !== 4014) {
            this.leave("Discord 语音恢复超时，正在重新建立加密连接。", true, "session_restart", detail);
            this.join(); // waits for the previous OP 4 acknowledgement
            return;
          }
          this.leave("Discord 语音或 DAVE 加密会话未就绪，请用 !join 重试。", true, "setup_timeout", detail);
          return;
        }
      }
      // DAVE can transition after the SDK's Ready event, with no status change.
      this.watcher = this.clock.after(120, () => { if (this.conn === conn) this.check(); });
    } catch {
      this.leave("无法接收 Discord 音频，请检查语音组件后重新加入。", true, "attach_failed");
    }
  }

  attach(conn) {
    const stream = conn.receiver.subscribe(this.userId, {
      end: { behavior: this.sdk.EndBehaviorType.Manual },
    });
    const input = this.input = { stream, decoder: null };
    const failed = () => {
      if (this.input !== input) return;
      const now = this.clock.now();
      this.receiverFailures = this.receiverFailures.filter(t => now - t < 30000);
      if (this.receiverFailures.length >= 3) {
        this.leave("Discord 音频接收连续失败，请用 !join 重试。", true, "receiver_failed");
        return;
      }
      this.receiverFailures.push(now);
      this.retryAt = now + 240 * this.receiverFailures.length;
      this.waitingSince = now;
      this.detach();
      this.emit({ type: "voice", active: false, voiceReason: "receiver_retry",
        message: "Discord 语音接收中断，正在恢复收音。" });
    };
    stream.on("error", failed);
    stream.once("close", failed);
    input.decoder = this.makeCodec();
    stream.on("data", (packet) => {
      if (this.input !== input || this.current() !== conn || !this.getAccess(this.guild)) return;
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
    this.wasReceiving = true;
    this.recovering = false;
    this.reportReady();
  }

  reportReady() {
    this.emit({ type: "voice", active: true, voiceReason: "ready", canSpeak: this.canSpeak,
      message: this.canSpeak ? "已接入 Discord 语音频道。" : "已接入 Discord 语音频道，仅接收语音。" });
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
  suspend(detail = "shard_reconnecting") {
    const follow = this.requested || !this.isHere(this.userId);
    this.offline = true;
    // Do not start a new recovery window after an explicit leave.
    const message = this.conn || this.recovering ? "Discord 连接暂时中断，已停止当前语音。" : undefined;
    this.leave(message, true, "gateway_lost", detail);
    this.requested = follow;
  }

  resume(guild) {
    this.guild = guild;
    // A refreshed guild may replace the cache without individual state events.
    // Check it before our own OP 4 can turn a removal into an apparent ack.
    if (this.recovering) {
      if (!this.isHere(this.userId)) this.leave(undefined, true, "owner_left");
      else this.checkRemoval(guild.voiceStates.cache.get(this.botId)?.channelId);
    }
    if (this.requested) this.refreshAccess();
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
      this.recovering = false;
      this.emit({ type: "voice", active: false, message: "Discord 尚未确认退出语音，请用 !join 或重新进入频道重试。" });
      return;
    }
    pending.timer = this.clock.after(120, () => {
      if (this.departure === pending) this.flushDeparture();
    });
  }

  leave(message, notify = true, voiceReason = "leave", voiceDetail) {
    const conn = this.conn;
    // A temporary loss retires the SDK connection, not the host's voice session.
    const recovering = this.recovering;
    this.recovering = (voiceReason === "gateway_lost" || voiceReason === "session_restart") &&
      (recovering || !!conn);
    this.conn = null;
    this.requested = false;
    this.clock.cancel(this.watcher);
    this.detach();
    const needLeave = conn && (this.offline || this.guild.voiceStates.cache.get(this.botId)?.channelId ||
      this.entered !== this.epoch);
    if (conn && conn.state.status !== this.sdk.VoiceConnectionStatus.Destroyed) {
      try { conn.destroy(false); } catch { /* the gateway may have already closed */ }
    }
    if (this.offline && this.departure) {
      // An accepted OP 4 can still be acknowledged during gateway replay.
      this.clock.cancel(this.departure.timer);
      this.departure.timer = null;
    } else if (needLeave || (this.departure && !this.departure.timer && !this.departure.sending)) {
      this.clock.cancel(this.departure?.timer);
      this.departure = { until: this.clock.now() + SETUP_TIMEOUT_MS, sent: false };
      if (!this.offline) this.flushDeparture();
    }
    if (!notify) {
      this.clock.cancel(this.departure?.timer);
      this.departure = null;
    }
    if (notify && (conn || message || recovering)) {
      this.emit({
        type: "voice", active: false, voiceReason,
        ...(voiceDetail && { voiceDetail }),
        message: message || "已退出 Discord 语音频道。",
      });
    }
  }

  checkRemoval(channelId, beforeChannel) {
    const pending = this.departure;
    // A null state is our acknowledgement only after OP 4 was sent (or
    // synchronously inside sendPayload). A move is never an acknowledgement.
    if (channelId === this.voiceId || !this.requested) return;
    if (!channelId) {
      if (!pending || pending.sent || pending.sending) return;
      if (beforeChannel !== this.voiceId && (!this.recovering || this.entered !== this.epoch)) return;
    }
    this.botRemoved();
  }

  botRemoved() {
    this.leave("Discord 已将机器人移出所选语音频道，可用 !join 重新接入。", true, "bot_removed");
  }

  stateChanged(before, after) {
    if (after.guild.id !== this.guild.id) return;
    if (after.id === this.botId) {
      if (this.departure || (this.offline && this.recovering)) {
        this.checkRemoval(after.channelId, before.channelId);
        if (this.departure?.sent && !this.departure.sending && !after.channelId) this.finishDeparture();
      } else if (this.conn && after.channelId === this.voiceId) {
        this.entered = this.epoch;
        this.check();
      } else if (this.conn && (after.channelId || this.entered === this.epoch)) {
        // A null state from the previous leave can arrive while the new
        // connection is still signalling. Only an entered epoch can be kicked.
        this.botRemoved();
      }
      return;
    }
    if (after.id !== this.userId) return;
    if (after.channelId !== this.voiceId) {
      this.leave(undefined, true, "owner_left");
    } else if (before.channelId !== this.voiceId) {
      // The guild object itself can be replaced during a reconnect. Recheck
      // membership against the restored cache when the join actually starts.
      if (this.offline) this.requested = true;
      else this.join();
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
