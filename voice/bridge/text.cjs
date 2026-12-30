"use strict";

const { randomUUID } = require("node:crypto");

function cut(text, limit) {
  if (text.length <= limit) return text;
  const end = /[\uD800-\uDBFF]/.test(text[limit - 1]) ? limit - 1 : limit;
  return text.slice(0, end);
}

function splitText(text, spans) {
  const parts = [];
  let offset = 0;
  while (text) {
    let chunk = cut(text, 2000);
    if (chunk.length < text.length) {
      const line = chunk.lastIndexOf("\n");
      if (line >= 1500) chunk = chunk.slice(0, line + 1);
    }
    const length = spans && Array.from(chunk).length;
    if (chunk.trim()) {
      parts.push(chunk);
      if (spans) spans.push([offset, length]);
    }
    if (spans) offset += length;
    text = text.slice(chunk.length);
  }
  return parts;
}

function payload(content) {
  return { content, allowedMentions: { parse: [], repliedUser: false } };
}

function generation(gen) {
  if (!Number.isSafeInteger(gen) || gen < 0) throw new Error("Invalid generation");
  return gen;
}

const MENUS = [
  ["profiles", "频道", "!channel"], ["models", "模型", "!model"], ["efforts", "思考", "!effort"],
  ["providers", "服务", "!provider"], ["asr", "识别", "!asr"], ["presets", "快捷档位", "!preset"],
];

// Store the commands locally. Only an index, scoped to the current panel
// message and revision, is sent back by a Discord component interaction.
function panelView(data, voiceStatus, page = 0, rich = false) {
  const prefix = "voice:" + randomUUID() + ":";
  const actions = new Map();
  const action = (command) => {
    const id = prefix + actions.size;
    actions.set(id, command);
    return id;
  };
  const button = (label, command, style = 2) =>
    ({ type: 2, style, label, custom_id: action(command) });
  const row = (...components) => ({ type: 1, components });
  const menus = [], primary = [];
  const quick = Array.isArray(data.presets) ? data.presets.filter(k => typeof k === "string" && k.trim()) : [];
  const selected = data.selected ?? {};
  const titleOf = (key, value) => {
    const map = key === "profiles" ? data.labels : key === "presets" ? data.presetLabels : null;
    const title = map && Object.hasOwn(map, value) && map[value];
    return typeof title === "string" && title.trim() ? title : value;
  };
  for (const [key, label, command] of MENUS) {
    const values = Array.isArray(data[key])
      ? data[key].filter(value => typeof value === "string" && value.trim()) : [];
    for (let start = 0; start < values.length; start += 25) {
      const group = values.slice(start, start + 25);
      const top = !start && ["profiles", "models", "efforts"].includes(key);
      (quick.length && top ? primary : menus).push({
        type: 3, placeholder: label + (values.length > 25 ? " · " + (start + 1) + "–" + (start + group.length) : ""),
        custom_id: action(group.map((value) => command + " " + value)),
        options: group.map((value, i) => ({
          label: cut(titleOf(key, value), 100), value: String(i), default: selected[key] === value,
        })),
      });
    }
  }
  const extra = quick.length ? 1 : 0;
  const pages = extra + Math.max(1, Math.ceil(menus.length / 3));
  page = Math.min(pages - 1, Math.max(page, 0));
  const components = [];
  if (extra && page === 0) {
    // Three selectors and two button rows fit on one native Discord card.
    for (const menu of primary) components.push(row(menu));
    const providers = Array.isArray(data.providers) ? data.providers : [];
    const switches = providers.filter(p => p && p !== selected.providers).slice(0, 2)
      .map(p => button(cut(p + " · 沿用设置", 80), "!provider " + p));
    const favorites = quick.slice(0, 3).map(k =>
      button(cut(titleOf("presets", k), 80), "!preset " + k, 1));
    components.push(row(...switches, ...favorites));
    const next = Array.isArray(data.asr) && data.asr.find(k => k && k !== selected.asr);
    const asr = next ? button(cut("识别 → " + next, 80), "!asr " + next, 1) : button("刷新", "!panel");
    components.push(row(asr,
      button("插话" + (data.barge ? "开" : "关"), "!bargein " + (data.barge ? "off" : "on"), data.barge ? 3 : 2),
      button("户外" + (data.outdoor ? "开" : "关"), "!outdoor " + (data.outdoor ? "off" : "on"), data.outdoor ? 3 : 2),
      button("新开对话", "!new"), button("更多 ›", 1)));
  } else {
    components.push(row(
      button("停止", "!stop", 4), button("新对话", "!new", 1),
      button("插话" + (data.barge ? "开" : "关"), "!bargein " + (data.barge ? "off" : "on"), data.barge ? 3 : 2),
      button("户外" + (data.outdoor ? "开" : "关"), "!outdoor " + (data.outdoor ? "off" : "on"), data.outdoor ? 3 : 2),
      button("刷新", "!panel"),
    ));
    const controls = [];
    if (voiceStatus) controls.push(button("加入语音", "!join"), button("退出语音", "!leave"));
    if (page > 0) controls.push(button("上一页", page - 1));
    if (page + 1 < pages) controls.push(button("下一页", page + 1));
    if (controls.length) components.push(row(...controls));
    const start = 3 * (page - extra);
    for (const menu of menus.slice(start, start + 3)) components.push(row(menu));
  }
  let title = "**Voice**";
  if (voiceStatus) title += " · " + voiceStatus;
  if (pages > 1) title += " · " + (page + 1) + "/" + pages;
  const summary = typeof data.text === "string" ? data.text.trim() : "";
  const body = { ...payload(cut(summary ? title + "\n" + summary : title, 2000)), components };
  if (rich && data.state && selected.profiles) {
    const field = (name, value, inline = true) => ({ name, value: cut(String(value || "未设置"), 380), inline });
    const { agent, shared, listening, voice, muted, synthesizer, outdoor, asrLabel, origin } = data.state;
    const provider = selected.providers || agent;
    const service = ({ codex: "Codex", agy: "Antigravity", claude: "Claude Code", chat_api: "Chat API" })[provider];
    const phase = outdoor?.phase;
    const outside = !data.outdoor ? "关" : phase === "hot" ?
      "开 · 还剩 " + Math.ceil(outdoor.remaining_ms / 1000) + " 秒" :
      phase === "standby" ? "开 · 等待唤醒" : "开 · 对话中";
    const fields = [
      field("对话频道", titleOf("profiles", selected.profiles)), field("对话后端", service || provider),
      field("模型", selected.models || "默认模型"), field("思考等级", selected.efforts || "默认"),
      field("插话打断", data.barge ? "开 · 建议戴耳机" : "关 · 防回声"),
      field("语音识别", asrLabel || selected.asr || "未启用"),
      field("户外模式", outside),
    ];
    if (voice) {
      fields.push(field("Discord 语音", voiceStatus || "未连接"));
      fields.push(field("语音合成", muted ? "已静音" : synthesizer || "未启用"));
      if (!listening) fields.push(field("提醒", "语音识别尚未就绪。可继续使用文字频道。", false));
    }
    if (origin) fields.push(field("发令频道", origin, false));
    const footer = shared ? "所有频道共用后端和模型，思考等级按选中频道保存。" :
      "模型和思考等级只应用于面板选中频道。";
    body.content = "";
    body.embeds = [{
      title: "Voice 控制面板" + (pages > 1 ? "  ·  " + (page + 1) + "/" + pages : ""),
      color: voice && !listening ? 0xd08736 : 0x267769, fields,
      timestamp: new Date().toISOString(), footer: { text: footer },
    }];
  }
  return { data, page, actions, body };
}

// Serialize REST writes without blocking audio or the input pipe. A pending
// snapshot is replaced in place. If a send has already left the process,
// reuse its returned message for the next edit, even after a newer delta.
class TextQueue {
  constructor({ channels, emit, fail, voiceStatus, canEmbed = () => false, activity }) {
    Object.assign(this, { channels, emit, fail, voiceStatus, canEmbed, activity });
    this.queued = 0;
    this.drafts = new Map();
    this.panels = new Map();
    this.retired = -1;
    this.closed = false;
    this.pending = Promise.resolve();
  }

  close() {
    this.closed = true;
    this.drafts.clear();
    this.panels.clear();
  }

  cancel(gen, completed = false) {
    this.retired = Math.max(this.retired, generation(gen));
    for (const [id, draft] of this.drafts) {
      if (id <= this.retired) {
        this.drafts.delete(id);
        this.endProgress(draft, completed && id === gen);
      }
    }
  }

  endProgress(draft, completed = false) {
    // A REST send already underway can finish after cancellation. Serialize
    // cleanup behind it and never edit a completed answer.
    if (!draft.hadProgress) return;
    this.enqueue(async () => {
      if (draft.progress && draft.message) {
        await draft.message.edit(payload(completed ? "本次处理已结束。" : "本次回复已中断。"));
      }
    }, undefined, () => {}); // Best effort only; the user may already have deleted the draft.
  }

  interrupt(playing) {
    if (playing != null) this.retired = Math.max(this.retired, playing);
    for (const [gen, draft] of this.drafts) {
      this.retired = Math.max(this.retired, gen);
      this.endProgress(draft);
    }
    this.drafts.clear();
  }

  enqueue(job, id, onFailure = this.fail) {
    if (++this.queued === 1) this.activity?.();
    this.pending = this.pending.then(() => {
      if (!this.closed) return job();
    }).catch(() => {
      if (!this.closed) onFailure("Discord 发送或编辑失败，部分内容可能已送达。请检查频道权限。", id);
    }).finally(() => {
      if (--this.queued === 0) this.activity?.();
    });
  }

  send(event, witness = null) {
    const channel = this.channels.get(event.channel);
    if (!channel) throw new Error("Unselected channel");
    if (event.type === "panel") {
      this.enqueue(() => this.showPanel(event), event.id);
      return;
    }
    if (typeof event.text !== "string" || !event.text.trim()) throw new Error("Missing text");
    let draft;
    if (event.gen != null) {
      const gen = generation(event.gen);
      if (gen <= this.retired) return;
      draft = this.drafts.get(gen);
      if (!draft) {
        draft = { channel };
        this.drafts.set(gen, draft);
      }
      if (draft.channel !== channel) throw new Error("Unexpected channel change");
      if (draft.latest?.final) return;
      if (event.progress && !event.final) draft.hadProgress = true;
      draft.latest = event;
    }
    const current = () => !this.closed && (!draft ||
      (event.gen > this.retired && this.drafts.get(event.gen) === draft && draft.latest === event));
    this.enqueue(async () => {
      try {
        await this.write(event, witness, channel, draft, current);
      } finally {
        witness?.finish();
      }
    }, event.id, (message, id) => {
      // Never report a cancelled edit as a failure of a newer generation.
      if (draft && this.drafts.get(event.gen) !== draft) return;
      if (draft?.hadProgress && event.final) this.cancel(event.gen);
      this.fail(message, id, !draft || !!witness || !!draft.hadProgress);
    });
  }

  async write(event, witness, channel, draft, current) {
      if (!current()) return;
      if (witness && !witness.check()) throw new Error("Delivery revoked");
      const notice = witness && !draft;
      const text = notice ? `<@${witness.user}> ${event.text}` : event.text;
      const spans = witness && draft ? [] : null;
      const chunks = splitText(text, spans);
      if (notice && chunks.length !== 1) throw new Error("Notice must fit a single message");
      const ids = [];
      const record = (message, content) => {
        if (!witness) return;
        if (!/^[1-9][0-9]{15,19}$/.test(message?.id) || message.channelId !== event.channel ||
            message.guildId !== witness.guild || message.author?.id !== witness.bot ||
            message.content !== content || ids.includes(message.id)) throw new Error("Invalid delivery receipt");
        ids.push(message.id);
      };
      if (draft) {
        const first = chunks.shift();
        if (!draft.message) draft.message = await channel.send(payload(first));
        else if (draft.content !== first) {
          // A failed REST response doesn't prove the server missed the
          // final edit. Never overwrite a possibly delivered answer.
          if (event.final) draft.progress = false;
          const edited = await draft.message.edit(payload(first));
          if (witness && edited?.id !== draft.message.id) throw new Error("Unexpected edit");
          if (edited) draft.message = edited;
        }
        draft.progress = !!event.progress && !event.final;
        record(draft.message, first);
        draft.content = first;
        if (!event.final) chunks.length = 0;
      }
      for (const piece of chunks) {
        if (!current()) return;
        if (witness && !witness.check()) throw new Error("Delivery revoked");
        const body = payload(piece);
        if (notice) Object.assign(body, {
          allowedMentions: { parse: [], users: [witness.user], repliedUser: false },
          nonce: event.confirm.nonce, enforceNonce: true,
        });
        record(await channel.send(body), piece);
      }
      if (!current()) return;
      if (draft && event.final) this.cancel(event.gen);
      if (event.id) this.emit({ type: "sent", id: event.id, ...(witness && {
        request_id: event.id, target: event.confirm.target, purpose: event.confirm.purpose,
        message_id: ids[0], message_ids: ids, ...(draft && { gen: event.gen, spans }),
      }) });
  }

  async showPanel(event, page) {
    const previous = this.panels.get(event.channel);
    const view = panelView(event, this.voiceStatus(), page ?? previous?.page, this.canEmbed(event.channel));
    if (previous?.body.embeds && !view.body.embeds) view.body.embeds = [];
    let message;
    if (previous) {
      try {
        message = await previous.message.edit(view.body);
      } catch (error) {
        if (error.code !== 10008) throw error;
        if (this.closed || this.panels.get(event.channel) !== previous) return;
        this.panels.delete(event.channel);
      }
    }
    if (!message) message = await this.channels.get(event.channel).send(view.body);
    if (this.closed) return;
    this.panels.set(event.channel, { ...view, message });
    if (event.id && page == null) this.emit({ type: "sent", id: event.id });
  }

  async interact(interaction, dispatch, voiceOnly = false) {
    const view = this.panels.get(interaction.channelId);
    let command = view?.message.id === interaction.message.id && view?.actions.get(interaction.customId);
    // Apply voice intent in gateway order, even during replay. A late or
    // expired REST acknowledgement must never change a later decision.
    if (command === "!leave" || command === "!join") {
      dispatch(command);
      return interaction.deferUpdate();
    }
    if (voiceOnly) return;
    if (Array.isArray(command)) {
      const index = interaction.values?.[0];
      command = /^(0|[1-9][0-9]?)$/.test(index) ? command[Number(index)] : null;
    }
    if (command == null || command === false) {
      await interaction.reply({ ...payload("面板已更新，请使用最新的面板或发送 !panel。"), flags: 64 });
      return;
    }
    // Do not wait for the REST round trip before cancelling queued writes.
    if (command === "!stop") dispatch(command);
    await interaction.deferUpdate();
    if (command === "!stop") return;
    if (this.closed || this.panels.get(interaction.channelId) !== view) return;
    if (typeof command === "number") {
      this.enqueue(() => {
        if (this.panels.get(interaction.channelId) === view) return this.showPanel(view.data, command);
      });
    } else {
      dispatch(command, view.data.scope);
    }
  }
}

module.exports = { TextQueue, splitText, payload, panelView };
