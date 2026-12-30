"use strict";

const { CLOCK, Playback } = require("./audio.cjs");
const { VoiceLink } = require("./media.cjs");
const { TextQueue } = require("./text.cjs");

function validate(event) {
  const valid = (id) => typeof id === "string" && /^[1-9][0-9]{0,19}$/.test(id);
  if (event.type !== "connect" || !valid(event.guild) || !valid(event.user) ||
      !Array.isArray(event.channels) || !event.channels.every(valid) ||
      (event.voice !== "" && !valid(event.voice)) || (!event.voice && !event.channels.length) ||
      (event.sendOnly && (event.voice || event.receiveOnly)) ||
      [event.sendOnly, event.receiveOnly, event.barge].some(value => value != null && typeof value !== "boolean")) {
    throw new Error("Invalid destination");
  }
  const grants = event.grants ?? {};
  for (const name of Object.keys(grants)) {
    if (event.sendOnly || event.receiveOnly || !["initiative", "reminder", "screen"].includes(name) ||
        !Array.isArray(grants[name]) || grants[name].some(id => !event.channels.includes(id)) ||
        (name === "initiative" && grants[name].length !== 1)) throw new Error("Invalid grant");
  }
  return {
    ...(event.grants && { grants }),
    guild: event.guild, user: event.user, channels: [...new Set(event.channels)], voice: event.voice,
    barge: event.barge !== false, sendOnly: !!event.sendOnly, receiveOnly: !!event.receiveOnly,
  };
}

function createClient(config) {
  const { Client, GatewayIntentBits: Intents, Partials } = require("discord.js");
  const intents = [Intents.Guilds];
  const partials = [];
  if (config.channels.length && !config.sendOnly) {
    intents.push(Intents.GuildMessages, Intents.MessageContent, Intents.GuildMessageReactions);
    partials.push(Partials.Message, Partials.Reaction);
  }
  if (config.voice) intents.push(Intents.GuildVoiceStates);
  return new Client({ intents, partials, allowedMentions: { parse: [], repliedUser: false } });
}

function permissions(channel, user) {
  const permissions = channel.permissionsFor?.(user);
  // Text sends still go through the server's permission checks.
  return name => permissions?.has(name) !== false;
}

function writable(channel, user) {
  if (!channel || typeof channel.send !== "function") return false;
  const allowed = permissions(channel, user);
  return allowed("ViewChannel") && allowed(channel.isThread?.() ? "SendMessagesInThreads" : "SendMessages");
}

// Always resolve the bot's effective permissions on the current guild's
// channel. A refreshed guild can replace both the channel and its overwrites.
function voiceAccess(guild, config, user) {
  try {
    const channel = guild.channels.cache.get(config.voice);
    if (channel?.type !== 2 || channel.id !== config.voice || channel.guildId !== config.guild) return null;
    const allowed = channel.permissionsFor(user);
    if (allowed?.has("ViewChannel") !== true || allowed.has("Connect") !== true) return null;
    return { canSpeak: !config.receiveOnly && allowed.has("Speak") === true };
  } catch {
    return null;
  }
}

class Bridge {
  constructor({ emit, finish = () => {}, token, clientFor = createClient,
                getVoiceSdk = () => require("@discordjs/voice"), clock = CLOCK, makeCodec }) {
    Object.assign(this, { finish, token, clientFor, getVoiceSdk, clock, makeCodec });
    this.emit = event => {
      if (event.type === "audio" || event.type === "text" || event.type === "stop") {
        this.lastInteraction = this.clock.now();
      }
      if (!this.closed) emit(event);
      if (event.type === "voice") this.activity();
    };
    this.closed = this.ready = this.interrupted = false;
    this.channels = new Map();
    this.seen = new Set();
    this.inbox = [];
    this.pending = 0;
    this.lastInteraction = -Infinity;
    this.claims = new Set();
    this.notices = new Map();
    this.revision = 0;
  }

  fail(message, id) {
    if (this.closed) return;
    this.emit({ type: "error", message, ...(id && { id }) });
    this.close();
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.ready = false;
    this.inbox.length = 0;
    this.clock.cancel(this.timeout);
    this.text?.close();
    this.voice?.leave(null, false);
    // Do not wait for the REST queue here. An outstanding write cannot be
    // recalled, but no subsequent message or edit should start after close.
    Promise.resolve().then(() => this.client?.destroy()).catch(() => {}).finally(this.finish);
  }

  activity(token) {
    if (this.lifecycle && this.ready) this.emit({
      type: "_activity", token, online: this.available(),
      busy: !!(this.text.queued || this.inbox.length || this.pending ||
        this.voice?.recovering || (this.voice?.conn && !this.voice.input)),
    });
  }

  async track(operation) {
    if (++this.pending === 1) this.activity();
    try { return await operation; }
    finally { if (--this.pending === 0) this.activity(); }
  }

  receive(event) {
    if (this.closed) return;
    try {
      if (event.type === "close") return this.close();
      if (!this.config) {
        this.lifecycle = event.lifecycle === true;
        return this.connect(validate(event));
      }
      if (!this.ready) throw new Error("Unexpected command");
      if (this.lifecycle && event.type === "_idle_check") return this.activity(event.token);
      if (this.config.receiveOnly) {
        return this.emit({ type: "notice", message: "仅接收模式不会发送消息或音频。", failed: true, id: event.id });
      }
      if (this.config.sendOnly && (event.type !== "text" || event.gen != null)) throw new Error("Expected text");
      switch (event.type) {
        case "text": case "panel":
          this.sendText(event);
          break;
        case "grants": {
          const next = validate({ ...this.config, type: "connect", grants: event.grants });
          this.revision += 1;
          this.notices.clear();
          this.config.grants = next.grants;
          break;
        }
        case "cancel_notice":
          this.notices.delete(event.id);
          break;
        case "cancel_text":
          this.text.cancel(event.gen, event.completed === true);
          break;
        case "barge":
          if (this.voice) this.voice.barge = !!event.enabled;
          break;
        case "pcm": case "end": case "pause": case "resume": case "stop":
          if (!this.config.voice) throw new Error("Voice not configured");
          // A missing Connect permission or unavailable voice SDK leaves text usable.
          // Use normal disconnected-playback accounting for any packets already in flight.
          if (this.voice) this.voice.playback.receive(event);
          else {
            this.silentPlayback ??= new Playback({ emit: this.emit, connection: () => null, clock: this.clock });
            this.silentPlayback.receive(event);
          }
          break;
        default:
          throw new Error("Unknown command");
      }
    } catch {
      this.fail("Discord 桥接请求无效，请检查模式和所选频道。", event?.id);
    }
  }

  sendText(event) {
    if (!this.config.channels.includes(event.channel)) throw new Error("Unselected channel");
    if (!writable(this.channels.get(event.channel), this.client.user)) {
      const message = "Discord 所选文字频道不可发送，请检查查看和发送消息权限。";
      if (this.config.sendOnly) return this.fail(message, event.id);
      return this.emit({ type: "notice", message, failed: true, id: event.id });
    }
    if (!event.confirm) return this.text.send(event);
    const { target, purpose, request_id: request, nonce } = event.confirm;
    const reply = purpose === "reply";
    const deny = () => this.emit({ type: "notice", failed: true, id: event.id,
      message: "未向指定受众发送消息，请核对连接、频道与联系授权。" });
    const permitted = () => this.available() && event.type === "text" &&
      target?.guild_id === this.config.guild && target.user_id === this.config.user &&
      target.channel_id === event.channel && event.id === request && /^[a-f0-9]{32}$/.test(request) &&
      !this.config.sendOnly && !this.config.receiveOnly &&
      writable(this.channels.get(event.channel), this.client.user) &&
      (reply ? event.gen != null && event.final === true :
        event.gen == null && /^[a-f0-9]{16,24}$/.test(nonce) &&
        ["initiative", "reminder", "screen"].includes(purpose) && this.config.grants?.[purpose]?.includes(event.channel) &&
        (purpose !== "initiative" || this.clock.now() - this.lastInteraction >= 300_000));
    if (!permitted()) return deny();
    const revision = this.revision;
    if (!reply) {
      if (this.claims.has(nonce)) return deny();
      this.claims.add(nonce);
      this.notices.set(request, event);
    }
    const start = this.clock.now();
    this.text.send(event, {
      user: this.config.user, bot: this.client.user.id, guild: this.config.guild,
      check: () => permitted() && (reply || (this.notices.get(request) === event && revision === this.revision &&
        (purpose !== "initiative" || this.clock.now() - start < 10_000))),
      finish: () => this.notices.delete(request),
    });
  }

  connect(config) {
    this.config = config;
    let token;
    try { token = this.token(); }
    catch { return this.fail("无法读取所选 .env 文件中的机器人令牌，请在本机检查设置。"); }
    if (!token) return this.fail("请在本机设置 VOICE_DISCORD_TOKEN 后重启 Voice。");
    this.timeout = this.clock.after(40_000, () => this.fail("Discord 连接超时，请检查网络和机器人配置。"));
    const client = this.client = this.clientFor(config);
    const disconnected = () => this.fail("Discord 连接已中断，请重新连接。");
    client.on("error", disconnected);
    client.on("invalidated", disconnected);
    const selectedShard = (id) => this.shardId == null || id === this.shardId;
    client.on("shardDisconnect", (_, id) => { if (selectedShard(id)) disconnected(); });
    client.on("shardReconnecting", id => {
      if (selectedShard(id)) {
        this.shardOffline = true;
        this.suspend("shard_reconnecting");
      }
    });
    const back = id => {
      if (selectedShard(id)) {
        this.shardOffline = false;
        this.resume();
      }
    };
    client.on("shardResume", back);
    client.on("shardReady", back);
    client.on("guildUnavailable", guild => { if (guild.id === config.guild) this.suspend("guild_unavailable"); });
    client.on("guildAvailable", guild => { if (guild.id === config.guild) this.resume(); });
    client.on("guildDelete", guild => { if (guild.id === config.guild) disconnected(); });
    client.on("clientReady", () => {
      this.clientReady = true;
      this.resume();
    });
    if (!config.sendOnly) {
      client.on("voiceStateUpdate", (before, after) => {
        // Replayed departures still revoke a session while joins are suspended.
        if (this.ready) this.voice?.stateChanged(before, after);
      });
      client.on("messageCreate", (message) => this.message(message));
      client.on("messageReactionAdd", (reaction, user) => this.reaction(reaction, user));
      if (!config.receiveOnly) {
        client.on("interactionCreate", (interaction) => this.interaction(interaction));
      }
    }
    client.login(token).catch(() => this.fail("Discord 登录失败，请检查机器人令牌、网关权限和网络。"));
  }

  async initialize(guild, revision) {
    const { config, client } = this;
    const current = () => !this.closed && revision === this.revision && !this.interrupted;
    const channels = new Map(), warnings = [];
    let voice;
    const fetch = async (id) => {
      try {
        const channel = await client.channels.fetch(id);
        if (channel?.id === id && channel.guildId === guild.id) return channel;
      } catch { /* an inaccessible channel need not disable another configured one */ }
      return null;
    };
    for (const id of config.channels) {
      const channel = await fetch(id);
      if (!current()) return;
      if (!channel?.isTextBased() || !permissions(channel, client.user)("ViewChannel")) {
        warnings.push("无法查看文字频道 " + id + "，请检查频道 ID 和查看权限。");
        continue;
      }
      if (!config.receiveOnly && !writable(channel, client.user)) {
        warnings.push("文字频道 " + id + " 缺少发送消息权限。");
        if (config.sendOnly) continue;
      }
      channels.set(id, channel);
    }
    if (config.voice) {
      const channel = await fetch(config.voice);
      if (!current()) return;
      const getAccess = currentGuild => voiceAccess(currentGuild, config, client.user);
      const access = channel && getAccess(guild);
      if (!access) {
        warnings.push("无法连接语音频道，请检查语音频道 ID、查看和连接权限。");
      } else {
        if (!config.receiveOnly && !access.canSpeak) warnings.push("语音频道缺少说话权限，仍可接收语音。");
        try {
          voice = new VoiceLink({
            guild, userId: config.user, botId: client.user.id, voiceId: config.voice, barge: config.barge, getAccess,
            sdk: this.getVoiceSdk(), emit: this.emit, clock: this.clock, makeCodec: this.makeCodec,
          });
        } catch {
          warnings.push("无法加载 Discord 语音组件，请检查 Node.js 版本和依赖。");
        }
      }
    }
    if (!current()) return;
    if (guild.available === false) return this.suspend("guild_unavailable");
    if (!channels.size && !voice) return this.fail(warnings.join(" "));
    this.voice = voice;
    this.channels = channels;
    this.text = new TextQueue({
      channels: this.channels, emit: this.emit,
      activity: () => this.activity(),
      fail: (message, id, plainText) => {
        if (plainText && !config.sendOnly) this.emit({ type: "notice", message, id, failed: true });
        else this.fail(message, id);
      },
      voiceStatus: () => this.voice && (this.voice.current() ? "语音已连接" : "语音未连接"),
      canEmbed: channel => this.channels.get(channel)?.permissionsFor?.(client.user)?.has("EmbedLinks") === true,
    });
    this.clock.cancel(this.timeout);
    this.ready = true;
    this.emit({ type: "ready", voiceActive: false });
    for (const message of warnings) this.emit({ type: "notice", message });
    if (this.voice && !this.voice.join() && !this.voice.isHere(config.user)) {
      this.emit({ type: "voice", active: false, message: "等待所选用户进入 Discord 语音频道。" });
    }
    this.replay();
    this.activity();
  }

  available() {
    return this.ready && !this.interrupted;
  }

  suspend(detail = "shard_reconnecting") {
    if (this.closed || this.interrupted) return;
    this.interrupted = true;
    this.revision++;
    this.initializing = false;
    if (!this.ready) return;
    this.activity();
    this.voice?.suspend(detail);
    this.timeout = this.clock.after(15_000, () => this.fail("Discord 长时间断开，请重新连接。"));
  }

  resume() {
    if (this.closed || !this.clientReady || this.shardOffline || this.available() || this.initializing) return;
    const guild = this.client.guilds.cache.get(this.config.guild);
    if (guild?.id !== this.config.guild || this.client.user.id === this.config.user) {
      return this.fail("请检查 Discord 服务器与用户 ID，确认机器人已加入。");
    }
    this.shardId = guild.shardId;
    if (guild.available === false) return this.suspend("guild_unavailable");
    this.interrupted = false;
    if (!this.ready) {
      this.initializing = true;
      const revision = ++this.revision;
      this.initialize(guild, revision).catch(() => {
        if (revision === this.revision) this.fail("请检查机器人所在的服务器、目标频道 ID 和频道权限。");
      }).finally(() => { if (revision === this.revision) this.initializing = false; });
      return;
    }
    this.clock.cancel(this.timeout);
    this.voice?.resume(guild);
    this.replay();
    this.activity();
  }

  replay() {
    for (const deliver of this.inbox.splice(0)) deliver();
  }

  selected(guildId, channelId, user) {
    return !this.closed && user && !user.bot && user.id === this.config.user &&
      guildId === this.config.guild && this.config.channels.includes(channelId);
  }

  message(message) {
    if (!this.selected(message.guildId, message.channelId, message.author) || message.webhookId ||
        message.system || this.seen.has(message.id)) return;
    if (!this.available()) {
      // RESUMED can follow a batch of replayed messages. Keep voice commands
      // ordered with moves and removals. Only their replies wait for RESUMED.
      if (!this.config.receiveOnly && message.reference?.type !== 1 && this.channels.has(message.channelId) && !message.attachments?.size) {
        const action = message.content?.trim().replace(/^！/, "!").toLowerCase();
        if (action === "!stop") this.text?.interrupt();
        if (this.voice && (action === "!leave" || action === "!join")) {
          this.remember(message.id);
          return this.handleVoiceCommand(message.channelId, action);
        }
      }
      this.inbox.push(() => this.message(message));
      return;
    }
    if (!this.channels.has(message.channelId)) return;
    const attachments = Array.from(message.attachments?.values() ?? [], file => ({
      name: file.name || "file", description: file.description || "", url: file.url, size: file.size,
    }));
    if (!message.content?.trim() && !attachments.length) return;
    this.lastInteraction = this.clock.now();
    this.remember(message.id);
    this.dispatch(message.channelId, message.id, message.content || "", message, attachments);
  }

  remember(id) {
    this.seen.add(id);
    if (this.seen.size > 1024) this.seen.delete(this.seen.values().next().value);
  }

  handleVoiceCommand(channel, action) {
    this.lastInteraction = this.clock.now();
    const text = this.voiceCommand(action);
    const reply = () => this.sendText({ type: "text", channel, text });
    if (this.available()) reply();
    else this.inbox.push(reply);
  }

  voiceCommand(action) {
    if (action === "!leave") {
      this.voice?.leave();
      return "已离开语音频道。";
    }
    if (!this.voice) return this.config.voice
      ? "语音频道不可用，请检查权限和 Voice 提示。" : "请先在 Voice 中选择语音频道。";
    return this.voice.join() ? "已请求连接所选语音频道。" : "请先进入所选语音频道，并检查机器人权限。";
  }

  dispatch(channel, id, text, source, attachments = [], scope) {
    if (!this.available()) return;
    const reply = (content) => this.sendText({ type: "text", channel, text: content });
    const forwarded = source?.reference?.type === 1;
    if (!this.config.receiveOnly && !attachments.length && !forwarded) {
      if (/^！(?:join|leave|stop|panel|status|reset|new|bargein|outdoor|channel|asr|model|effort|provider)(?:\s|$)/i.test(text.trim())) {
        text = "!" + text.trim().slice(1);
      }
      const action = text.trim().toLowerCase();
      if (source && (action === "!panel" || action === "!status")) this.text.panels.delete(channel);
      if (action === "!stop") {
        this.text.interrupt(this.voice?.playback.active?.gen);
        this.voice?.playback.interrupt();
        this.emit({ type: "interrupt" });
        if (source?.react) return source.react("🛑").catch(() => {
          if (this.available()) reply("已停止当前回复。");
        });
        return reply("已停止当前回复。");
      }
      if (action === "!join" || action === "!leave") return this.handleVoiceCommand(channel, action);
      if (action === "!reset") text = "!new";
    }
    this.emit({ type: "text", channel, id, text, ...(attachments.length && { attachments }),
      ...(forwarded ? { forwarded: true } : source?.reference?.messageId && { reply_id: source.reference.messageId }),
      ...(scope && { scope }) });
  }

  async reaction(reaction, user) {
    const original = reaction.message;
    if (!this.selected(original.guildId, original.channelId, user)) return;
    if (!this.available()) {
      this.inbox.push(() => this.reaction(reaction, user));
      return;
    }
    if (!this.channels.has(original.channelId)) return;
    let message;
    try { message = original.partial ? await this.track(original.fetch()) : original; }
    catch {
      this.emit({ type: "notice", message: "无法读取表情对应的旧消息，请检查消息是否存在及读取历史消息权限。" });
      return;
    }
    if (!this.selected(message.guildId, message.channelId, user) || message.channelId !== original.channelId ||
        message.author?.id !== this.client.user.id || message.webhookId || !reaction.emoji?.name) return;
    if (!this.available()) {
      this.inbox.push(() => this.reaction({ message, emoji: reaction.emoji }, user));
      return;
    }
    const content = (message.content || "").trim();
    if (content.startsWith("🎙️")) return;
    const emoji = reaction.emoji.id ? ":" + reaction.emoji.name + ":" : reaction.emoji.name;
    const chars = [...content.replace(/\s+/g, " ")];
    const excerpt = chars.length > 80 ? chars.slice(0, 80).join("") + "…" :
      chars.join("") || (message.attachments?.size ? "[图片/附件]" : "");
    this.emit({ type: "reaction", channel: message.channelId, emoji, excerpt });
  }

  interaction(interaction) {
    const card = interaction.message;
    if (!this.ready || !this.channels.has(interaction.channelId) ||
        !this.selected(interaction.guildId, interaction.channelId, interaction.user) ||
        !interaction.isMessageComponent() || card?.author?.id !== this.client.user.id ||
        card.webhookId || card.reference?.type === 1 || card.guildId !== interaction.guildId ||
        card.channelId !== interaction.channelId ||
        !interaction.customId.startsWith("voice:") || this.seen.has(interaction.id)) return;
    this.remember(interaction.id);
    this.track(this.text.interact(interaction, (command, scope) => {
      if (command === "!join" || command === "!leave") return this.handleVoiceCommand(interaction.channelId, command);
      this.dispatch(interaction.channelId, interaction.id, command, undefined, [], scope);
    }, this.interrupted))
      .catch(error => {
        if (error?.code === 10062 || error?.code === 40060) return;
        this.emit({ type: "notice", message: "Discord 面板操作失败，请发送 !panel 刷新。" });
      });
  }
}

// The path is local process configuration. No Discord message can select it.
// Parse data only, without sourcing the file or changing the process environment.
function botToken(env) {
  if (!env.VOICE_DISCORD_TOKEN_FILE) return env.VOICE_DISCORD_TOKEN;
  const text = require("node:fs").readFileSync(env.VOICE_DISCORD_TOKEN_FILE, "utf8");
  const file = require("node:util").parseEnv(text.replace(/^\uFEFF/, ""));
  const token = file.VOICE_DISCORD_TOKEN ?? file.DISCORD_TOKEN;
  if (typeof token !== "string" || !token.trim()) throw new Error("Missing bot token");
  return token.trim();
}

function main() {
  const lines = require("node:readline").createInterface({ input: process.stdin, crlfDelay: Infinity });
  const bridge = new Bridge({
    emit: (event) => process.stdout.write(JSON.stringify(event) + "\n", "utf8"),
    token: () => botToken(process.env),
    finish: () => { lines.close(); process.stdin.pause(); },
  });
  const failed = () => bridge.fail("Discord 桥接组件出错，请检查运行环境后重试。");
  process.on("uncaughtException", failed);
  process.on("unhandledRejection", failed);
  process.stdout.on("error", () => bridge.close());
  lines.on("line", (line) => {
    try { bridge.receive(JSON.parse(line)); }
    catch { bridge.fail("Discord 桥接需要一行一条 JSON 消息。"); }
  });
  lines.on("close", () => bridge.close());
}

module.exports = { Bridge, validate, createClient, botToken };
if (require.main === module) main();
