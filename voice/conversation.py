"""Live and typed conversations. The desktop and each external channel have separate agent histories."""
import asyncio
from contextlib import AsyncExitStack, aclosing
from copy import deepcopy
import json
import re

from . import plugins
from .asr_skill import protocol_for as asr_protocol_for, skill_for as asr_skill_for
from .attachments import prepare as prepare_attachments
from .controller import OutdoorWindow, SessionController
from .channel_api import BridgeActivity, ChannelReady, capabilities, validate_audience
from .channel_settings import EFFORTS, PROVIDERS, asr_command_targets, asr_name, provider_name
from .engines import Driver, Engines, Speech
from .models import CaptureSource, PlaybackSink, ProfileConfig, TurnEnvelope, VoiceState
from .voice_protocol import VoiceControlResult

REALTIME_ONLY = "插话打断和户外模式仅适用于实时通话，此渠道不支持。"
REALTIME_SWITCHES = {"barge", "outdoor_enabled"}

STATUS = {
    VoiceState.IDLE: "等待说话",
    VoiceState.LISTENING: "正在听",
    VoiceState.FINALIZING_ASR: "正在识别",
    VoiceState.THINKING: "正在回复",
    VoiceState.SPEAKING: "正在播报",
    VoiceState.RECLAIMING: "正在续播",
}


def _channel_audio(channel):
    # Recorded clips support ASR/TTS without signalling live call presence to extensions.
    return getattr(channel, "voice_active", True) or getattr(channel, "voice_messages_active", False)


def frontend_models(audio):
    # Keep NumPy and the optional recognizers out of text sessions. This
    # factory runs on a worker before the first live packet can arrive.
    from .audio_frontend import EnergyVAD, ParaformerSherpaStreamingASR, SileroSherpaVAD

    vad = (SileroSherpaVAD(audio["vad"]) if audio.get("vad") else
           EnergyVAD(float(audio.get("threshold", 0.018))))
    aux = ParaformerSherpaStreamingASR(audio["partial_asr"]) if audio.get("partial_asr") else None
    return vad, aux


class _TranscriptOnly:
    async def stream_reply(self, text):
        # The controller publishes the transcript before starting a reply.
        for delta in ():
            yield delta


class Conversation:
    external = False
    realtime = True

    def __init__(self, runtime, request, *, access=None):
        self.runtime = runtime
        self._access = access
        self.bank = runtime.bank
        self.emit = runtime.emit
        self.output = runtime.output
        self.request = request
        self.controller = self.frontend = self.mic = None
        self.extensions = None
        self.muted = request.get("muted", False)
        self.tts_unloaded = request.get("tts_unloaded", False)
        self.tts_unconfirmed = request.get("tts_unconfirmed", False)
        self.asr_unloaded = request.get("asr_unloaded", False)
        self._attaching = {}
        self._tts_change = asyncio.Lock()
        self._closing = False
        self.tts = self.asr = None
        self.audio = request.get("audio", {})
        try:
            window = float(self.audio.get("outdoor_window", 25))
        except (TypeError, ValueError):
            window = 25
        self.outdoor = OutdoorWindow(enabled=bool(self.audio.get("outdoor")), window_s=window)
        self.drivers = {}
        self.agent_specs = {}
        self._changes = asyncio.Lock()
        self._control_revision = 0
        self._controllable = False
        self._presets = {}
        self._asr_aliases: dict[str, tuple[str, ...]] = {}
        self.channel_panel = None
        if not self.external and request.get("agent", {}).get("name") == "cli":
            for provider, saved in request.get("cli_presets", {}).items():
                if provider in ("codex", "agy", "claude", "custom") and isinstance(saved, dict):
                    self._presets["desktop", provider] = dict(saved)
        self.speech = Speech(self.bank, None, lambda: self.runtime.speed)
        self.speech.set_skill(request.get("tts", {}).get("name"), request.get("tts_skill"))
        self.profiles = {"desktop": ProfileConfig("desktop", "")}
        self.agents = {"desktop": self.bank}
        self.needs_voice = request["action"] == "live"
        self.can_play = not self.external

    @property
    def discord_panel(self):
        return self.channel_panel

    @discord_panel.setter
    def discord_panel(self, value):
        self.channel_panel = value

    def _initial_agent(self, key):
        spec = self.request["agent"]
        panel = self.channel_panel
        if not self.external or spec.get("name") not in ("cli", "chat_api"):
            return spec
        options = spec.get("options", {})
        provider = options.get("provider") or "codex" if spec["name"] == "cli" else ""
        if spec["name"] == "cli":
            saved = self.request.get("cli_presets", {}) if panel and panel.use_presets else {}
            window = self.request.get("codex_window")
            for name in PROVIDERS:
                settings = {k: v for k, v in saved.get(name, {}).items()
                            if k in ("executable", "model", "models", "model_aliases", "effort")}
                if name == "codex" and type(window) is int and 0 < window < 2**63:
                    settings["args"] = json.dumps(["-c", f"model_context_window={window}"])
                scoped = panel.scoped(key, name, settings) if panel else settings
                if scoped:
                    self._presets[key, name] = scoped
            if panel and panel.provider and panel.provider != provider and provider != "custom":
                self._presets[key, provider] = panel.scoped(key, provider, options)
                provider = panel.provider
                options = dict(self._presets.get((key, provider), {}), provider=provider, cwd=options.get("cwd", ""))
        return dict(spec, options=panel.scoped(key, provider, options)) if panel else spec

    def update_breeze_reference(self, options):
        """Change the next utterance without replacing the shared server."""
        from .breeze import REFERENCES, missing_reference, same_server

        current = self.request.get("tts", {})
        if current.get("name") != "breeze" or missing_reference(options):
            return
        previous = current.get("options", {})
        if not same_server(previous, options):
            self.emit("notice", text="Breeze 服务配置已更改，请重新连接会话以使用新音色。")
            return
        updated = dict(previous, ref_language=options.get("ref_language", "zh"))
        for keys in REFERENCES.values():
            for key in keys:
                updated[key] = options.get(key, "")
        self.request["tts"] = dict(current, options=updated)
        self.speech.breeze_options = updated

    async def prepare(self):
        for key, group in self.agents.items():
            spec = self._initial_agent(key)
            engine = (await group.get("agent", spec, access=self._access)
                      if spec.get("name") else _TranscriptOnly())
            self.drivers[key] = Driver(engine)
            self.agent_specs[key] = spec
        async with self._tts_change:
            if not self.muted:
                await self._attach_tts()
        async with self._changes:
            if self.needs_voice and not self.asr_unloaded:
                self.asr = await self._attach_model("asr", self.request["asr"])
        self._asr_aliases = await asyncio.to_thread(self._load_asr_aliases)
        aliases = tuple(s.strip() for s in re.split("[,，、]", self.audio.get("aliases", "")) if s.strip())
        self.controller = SessionController(
            chunk_asr=self._decode, asr_engine_token=lambda: id(self.asr),
            preview_asr=lambda: getattr(self.asr, "supports_tail_preview", False) is True,
            asr_protocol=self._asr_protocol, asr_skill=self._asr_skill,
            profiles=self.profiles,
            drivers=self.drivers, driver_for_profile=self.drivers.__getitem__,
            tts=self.speech, output=self.output, sample_cursor=self.output.position,
            speech_available=lambda: bool(self.tts and not self.muted and (
                (_channel_audio(self.channel) and getattr(self.channel, "can_speak", True))
                if self.external else not self.runtime.dictating)), aliases=aliases,
            command_targets=self._targets, extensions=self.extensions,
            channel_label=plugins.label("channel", self.request["channel"]["name"]) if self.external else "桌面",
            flush_opening=True, voice_control=self._command if self.request.get("commands", True) else None,
            text_sink=lambda: PlaybackSink.CHANNEL if self.can_play else PlaybackSink.NONE,
        )
        self.output.controller = self.controller
        if self.extensions:
            await self.extensions.open(self.request["extensions"])
        async with self._changes:
            if self.needs_voice and self.asr is not None and not self.frontend:
                await self._start_frontend()
        if self.request["action"] == "live":
            self._controllable = True
            self._announce()

    async def _start_frontend(self):
        vad, aux = await asyncio.to_thread(frontend_models, self.audio)
        from .audio_frontend import CPUAudioFrontend

        source = CaptureSource.CHANNEL_VOICE if self.external else CaptureSource.MICROPHONE
        frontend = CPUAudioFrontend(
            self.controller, vad=vad, streaming_asr=aux, outdoor=self.outdoor, source=source,
            allow_barge_in=self.realtime and self.request.get("barge", True),
        )
        frontend.start()
        self.frontend = frontend
        self.needs_voice = True

    def _asr_protocol(self):
        if self.asr is None:
            return None
        name = self.request.get("asr", {}).get("name", "")
        return asr_protocol_for(self.asr, name=name, label=plugins.label("asr", name) if name else "")

    def _asr_skill(self):
        if self.asr is None:
            return None
        name = self.request.get("asr", {}).get("name", "")
        return asr_skill_for(self.asr, name=name, label=plugins.label("asr", name) if name else "")

    def _load_asr_aliases(self) -> dict[str, tuple[str, ...]]:
        table: dict[str, tuple[str, ...]] = {}
        active_name = self.request.get("asr", {}).get("name", "")
        for name in self.request.get("asr_choices", {}):
            try:
                engine = self.asr if self.asr is not None and name == active_name else plugins.load("asr", name)
                proto = asr_protocol_for(engine, name=name, label=plugins.label("asr", name))
            except Exception:
                continue
            if proto.aliases:
                table[name] = proto.aliases
        return table

    def _targets(self, profile):
        options = self.agent_specs[profile].get("options", {})
        targets = asr_command_targets(self.request.get("asr_choices", {}), self._asr_aliases)
        if self.external:
            for name, row in self.profiles.items():
                for alias in dict.fromkeys((name, row.label.lstrip("#"), row.command.lstrip("!"))):
                    if alias:
                        for phrase in (alias, alias + "频道"):
                            targets.append((phrase, {"profile_id": name}))
        for line in options.get("model_aliases", "").splitlines():
            alias, _, value = line.partition("=")
            if alias.strip() and value.strip():
                targets.append((alias.strip(), {"model": value.strip()}))
        for name in options.get("models", "").splitlines():
            if name.strip():
                targets.append((name.strip(), {"model": name.strip()}))
        return targets

    async def _decode(self, pcm, context, token):
        if id(self.asr) != token:
            raise ValueError("转录期间引擎已切换")
        return await self.bank.decode(self.asr, pcm, context)

    def _selection(self):
        profile = self.controller.selected_profile
        spec = self.agent_specs[profile]
        provider = (spec.get("options", {}).get("provider") or "codex") if spec["name"] == "cli" else ""
        return dict(profile=profile, provider=provider, revision=self._control_revision)

    def _announce(self, *, applied=""):
        if not self._controllable:
            return
        self._control_revision += 1
        scope = self._selection()
        profile = scope["profile"]
        spec = self.agent_specs[profile]
        options = spec.get("options", {})
        configurable = spec["name"] in ("cli", "chat_api")
        models = [options.get("model", ""), *options.get("models", "").splitlines()] if configurable else []
        if configurable:
            models += [line.partition("=")[2] for line in options.get("model_aliases", "").splitlines()]
        # The UI only needs option labels and a revision. Never return credentials,
        # command lines, system prompts, device paths or agent histories here.
        self.emit("controls", scope=scope, profiles=list(self.profiles), agent=spec["name"],
                  profile_labels={k: p.label for k, p in self.profiles.items() if p.label},
                  has_custom=(profile, "custom") in self._presets,
                  models=list(dict.fromkeys(m.strip() for m in models if m.strip())),
                  model=options.get("model", "") if configurable else "",
                  effort=options.get("effort", "") if configurable else "",
                  asr_engine="" if self.asr_unloaded else self.request.get("asr", {}).get("name", ""),
                  asr_choices=list(self.request.get("asr_choices", {})),
                  voice=bool(not self.external or getattr(self.channel, "voice_enabled", False)),
                  realtime=self.realtime,
                  listening=bool(self.frontend), tts=bool(self.tts and not self.muted),
                  outdoor_enabled=self.outdoor.enabled, barge=self.realtime and self.request.get("barge", True),
                  applied=applied)

    async def adjust(self, scope, field, value):
        """Local controls never post a channel message. Bind actions to what the panel showed."""
        async with self._changes:
            if not self._controllable:
                return
            applied = ""
            try:
                if scope != self._selection():
                    raise ValueError("会话设置已变化，请在当前频道重新选择。")
                profile = scope["profile"]
                spec = self.agent_specs[profile]
                if field in ("model", "effort"):
                    if spec["name"] not in ("cli", "chat_api") or not isinstance(value, str):
                        raise ValueError("该引擎未提供模型选择。")
                    if field == "effort" and value not in ("", "low", "medium", "high", "xhigh"):
                        raise ValueError("未知的思考等级")
                    if field == "model" and not value.strip() and spec["name"] == "chat_api":
                        raise ValueError("请填写模型 ID")
                elif field == "provider":
                    custom = value == "custom" and (profile, "custom") in self._presets
                    if spec["name"] != "cli" or not (custom or value in ("codex", "agy", "claude")):
                        raise ValueError("请选择已安装的命令行后端")
                elif field == "new_session":
                    if not spec["name"] or value is not True:
                        raise ValueError("请先启用对话引擎")
                elif field in ("barge", "outdoor_enabled"):
                    if not isinstance(value, bool):
                        raise ValueError("开关值无效")
                elif field not in ("profile_id", "asr_engine") or not isinstance(value, str):
                    raise ValueError("未知会话设置")
                turn = TurnEnvelope("control", 0, CaptureSource.CHANNEL_TEXT if self.external
                                    else CaptureSource.DESKTOP_TEXT, profile,
                                    self.profiles[profile].channel_id, PlaybackSink.NONE)
                await self._change_setting(turn, {field: value})
                applied = field
            except Exception as error:
                self.emit("notice", text=str(error) or "未能更新会话设置。")
            finally:
                self._announce(applied=applied)

    async def _change_setting(self, turn, patch):
        """Called with the session change lock held. Serialize text and panel choices."""
        if "provider" in patch:
            spec = self.agent_specs[turn.profile_id]
            if spec["name"] != "cli":
                raise ValueError("切换命令行后端需要先选择本机 Agent")
            if patch["provider"] == (spec.get("options", {}).get("provider") or "codex"):
                patch = {k: v for k, v in patch.items() if k != "provider"}
                if not patch:
                    return
        if self._shared_change(patch):
            await self._apply_command(turn, patch)
        elif patch.get("new_session") or "provider" in patch:
            async with self.controller.reset_session_context(turn.profile_id, stop_active=True):
                await self._apply_command(turn, patch)
        else:
            await self._apply_command(turn, patch)

    async def _command(self, turn, command):
        async with self._changes:
            try:
                if not self.realtime and command.settings_patch and command.settings_patch.keys() <= REALTIME_SWITCHES:
                    self.emit("notice", text=REALTIME_ONLY)
                    return VoiceControlResult(REALTIME_ONLY)
                result = await self._apply_command(turn, command.settings_patch)
                self._announce()
                return result
            except Exception as error:
                if command.remainder and not command.settings_patch.get("new_session"):
                    self.emit("notice", text=f"未能切换，将由原对话继续回答。{error}")
                raise

    async def direct_choice(self, turn, kind, value):
        """Resolve one complete owner request after checking the authoritative channel settings."""
        key = turn.profile_id
        spec = self.agent_specs[key]
        opts = spec.get("options", {})
        if kind == "profile_id":
            if value not in self.profiles:
                return "没找到这个频道，请用 !panel 查看已配置的频道。"
            await self._apply_command(turn, {kind: value})
            self._announce()
            return f"语音已切到{self.profiles[value].label or value}。"
        if spec["name"] not in ("cli", "chat_api") or kind not in ("effort", "relative", "model"):
            return "当前对话引擎不提供这个选项。"
        if kind == "relative":
            baseline = opts.get("effort")
            if baseline not in EFFORTS:
                return "当前思考等级不明确，请指定目标等级。"
            index = EFFORTS.index(baseline) + (1 if value == "高" else -1)
            if not 0 <= index < len(EFFORTS):
                return "已经到可用档位的边界，未调整。"
            kind, value = "effort", EFFORTS[index]
        if kind == "model" and value != opts.get("model") and not any(
                t.get("model") == value for _, t in self._targets(key)):
            return "未找到这个模型，请先在面板配置可选模型。"
        if kind == "effort" and value not in EFFORTS:
            return "当前没有这个思考等级。"
        await self._apply_command(turn, {kind: value})
        self._announce()
        if self.agent_specs[key].get("options", {}).get(kind) != value:
            return "未能核实设置，请检查面板。"
        return f"模型已切换到 {value}。" if kind == "model" else f"思考等级已调到 {value}。"

    def _shared_change(self, patch):
        return bool(self.external and self.channel_panel and self.channel_panel.shared
                    and patch.keys() & {"model", "provider", "effort"} and not patch.get("new_session"))

    async def _shared_agent(self, turn, key, patch):
        """Prepare every provider before retiring any channel. Model-only changes keep their history."""
        if "model" in patch and (not isinstance(patch["model"], str)
                                 or patch["model"].splitlines() != ([patch["model"]] if patch["model"] else [])):
            raise ValueError("模型 ID 只能有一行。")
        panel = self.channel_panel
        current = self.agent_specs[key]
        old = current.get("options", {})
        provider = (old.get("provider") or "codex") if current["name"] == "cli" else ""
        target = patch.get("provider", provider)
        switching = provider != target
        if switching and (not provider or target not in PROVIDERS):
            raise ValueError("共用模型时请选择内置的命令行后端。")
        updated, staged, previous = {}, {}, {}
        try:
            for name, spec in self.agent_specs.items():
                settings = dict(spec.get("options", {}))
                if switching:
                    previous[name, provider] = settings
                    settings = panel.scoped(name, target, self._presets.get((name, target), {}))
                    settings.update(provider=target, cwd=previous[name, provider].get("cwd", ""))
                if "model" in patch:
                    settings["model"] = patch["model"]
                if "effort" in patch and name == key:
                    settings["effort"] = patch["effort"]
                if settings == spec.get("options", {}):
                    continue
                updated[name] = dict(name=spec["name"], options=settings)
                if switching:
                    staged[name] = Engines()
                    await staged[name].get("agent", updated[name], access=self._access)

            async with AsyncExitStack() as stack:
                if switching:
                    for name in updated:
                        if self.controller.active_turn == turn and turn.profile_id == name:
                            continue
                        await stack.enter_async_context(self.controller.reset_session_context(name, stop_active=True))
                self._presets.update(previous)
                # No await between the first swap and the last. The finally block now owns the retired banks.
                for name, spec in updated.items():
                    if switching:
                        self.agents[name], staged[name] = staged[name], self.agents[name]
                        self.drivers[name] = Driver(self.agents[name].slots["agent"][2])
                    else:
                        self.agents[name].update_agent_options(spec)
                    self.agent_specs[name] = spec
                saved = panel.remember(key, target, patch)
                if saved:
                    self.emit("channel_settings", fields=saved)
        finally:
            if staged:
                results = await asyncio.gather(*(group.close() for group in staged.values()), return_exceptions=True)
                if any(isinstance(r, BaseException) for r in results):
                    self.emit("notice", text="有一个已停用的对话引擎未能正常关闭。")
        return switching

    async def _apply_command(self, turn, patch):
        changed = {}
        if self.extensions:
            self.extensions.activity()
        key = patch.get("profile_id", turn.profile_id)
        if key not in self.profiles:
            raise ValueError("未配置该对话频道")
        spec = self.agent_specs[key]
        if "provider" in patch and spec["name"] != "cli":
            raise ValueError("切换命令行后端需要先选择本机 Agent")
        options = dict(spec.get("options", {}))
        switching = "provider" in patch and patch["provider"] != (options.get("provider") or "codex")
        linked = self._shared_change(patch)
        if switching and not linked:
            self._presets[key, options.get("provider") or "codex"] = dict(options)
            previous = self._presets.get((key, patch["provider"]))
            if previous is not None:
                # Only launch options belong to the provider. The selected project
                # stays the same across switches.
                options = dict(previous, cwd=options.get("cwd", ""))
            else:
                for field in ("model", "executable", "args", "models", "model_aliases", "effort"):
                    options.pop(field, None)
        for field in ("provider", "model", "effort"):
            if field in patch and (field != "provider" or switching):
                options[field] = patch[field]

        old_asr = None if self.asr_unloaded else self.request.get("asr")
        if "asr_engine" in patch:
            selection = self.request.get("asr_choices", {}).get(patch["asr_engine"])
            if not selection:
                raise ValueError("请先在面板配置该识别引擎")
            changed["asr"] = selection
        try:
            if "asr" in changed:
                self.asr = await self.bank.get("asr", changed["asr"])
            if linked:
                switching = await self._shared_agent(turn, key, patch)
            elif options != spec.get("options", {}) or patch.get("new_session"):
                new = dict(name=spec["name"], options=options)
                engine = await self.agents[key].get("agent", new, access=self._access,
                                                    reset=bool(patch.get("new_session")))
                if self.extensions and patch.get("new_session"):
                    self.extensions.reset(key)
                self.drivers[key] = Driver(engine)
                self.agent_specs[key] = changed["agent"] = new
        except BaseException:
            if "asr" in changed:
                if old_asr and old_asr.get("name"):
                    self.asr = await self.bank.get("asr", old_asr)
                else:
                    self.asr = None
                    await self.bank.unload("asr")
            raise

        if "barge" in patch:
            enabled = changed["barge"] = self.request["barge"] = patch["barge"]
            if self.frontend:
                self.frontend.allow_barge_in = enabled
            if self.external and "barge" in self.features:
                self.channel.barge = enabled
                ready = getattr(self.channel, "ready", None)
                if self._controllable and (ready is None or ready.is_set()):
                    self.output.enqueue(dict(type="barge", enabled=enabled))
        if "outdoor_enabled" in patch:
            self.outdoor.enabled = patch["outdoor_enabled"]
            if self.frontend:
                self.frontend.refresh_outdoor()
            else:
                self.outdoor.refresh()
            self.audio["outdoor"] = self.outdoor.enabled
            changed["audio"] = self.audio
        if "asr" in changed:
            self.request["asr"] = changed["asr"]
            self.asr_unloaded = False
        if "profile_id" in patch and key != self.controller.selected_profile:
            await self.controller.select_profile(key)
        if changed and not self.external:
            self.request.update(changed)
            self.emit("settings", options=changed)
        elif self.external and isinstance(changed.get("barge"), bool):
            self.emit("settings", options={"barge": changed["barge"]})
        return VoiceControlResult("已新开对话。" if patch.get("new_session") else "已切换。", key,
                                  reset_context=switching or bool(patch.get("new_session")))

    def cancel_attachment(self, kind):
        # The channel may already own the startup lock or be next in line
        # behind the desktop preload. Cancel only that acquisition, never run().
        task = self._attaching.pop(kind, None)
        if task and not task.done() and not task.cancelling():
            task.cancel()

    async def _attach_model(self, kind, spec):
        if not self.external:
            return await self.bank.get(kind, spec)
        task = self._attaching[kind] = asyncio.create_task(self.bank.get(kind, spec))
        try:
            return await task
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling() or kind in self._attaching:
                raise
            # The panel cancelled this acquisition. Failed close callbacks
            # remain in the shared bank and are checked by the unload request.
            return None
        finally:
            self._attaching.pop(kind, None)

    async def _attach_tts(self):
        spec = self.request.get("tts", {})
        if self.can_play and not self.tts_unloaded and not self.tts and spec.get("name"):
            self.tts = await self._attach_model("tts", spec)
            self.speech.engine = self.tts
            self.speech.engine_name = spec["name"] if self.tts is not None else ""

    def tts_release_failed(self):
        if self.tts_unconfirmed:
            return
        self.tts_unconfirmed = True
        self.emit("notice", text="语音合成卸载未确认，已暂停播报。请点击加载后重试。")
        self._announce()

    async def set_channel_tts(self, spec, *, engine=None, skill=None):
        """An explicit panel unload lasts until Load, independently of mute."""
        if spec is None:
            self.tts_unloaded = True
            self.cancel_attachment("tts")
        async with self._tts_change:
            if self._closing:
                raise RuntimeError("频道连接已变化，请重试语音合成操作。")
            if (spec is not None and not self.tts_unloaded and plugins.same_model_spec(self.request.get("tts"), spec)
                    and self.tts is not None and (engine is None or self.tts is engine)):
                self.speech.set_skill(spec["name"], skill)
                return  # Loading the current selection must not cut off a reply.
            if spec is None or self.tts is not None or "tts" in self.bank.slots:
                self.tts_unloaded = True
                self.tts = self.speech.engine = None
                self.speech.engine_name = ""
                if self.extensions:
                    self.extensions.note_mute()
                if self.controller:
                    await self.controller.stop_session_output("unload")
                    await self.controller.wait_for_tts_retirement()
                try:
                    await self.bank.unload("tts")
                except Exception:
                    self.tts_release_failed()
                    raise
            if spec is not None:
                self.request["tts"] = spec
                self.speech.set_skill(spec["name"], skill)
                self.speech.breeze_options = None
                self.tts_unloaded = False
                try:
                    if not self.muted:
                        await self._attach_tts()
                except BaseException:
                    self.tts_unloaded = True
                    raise
                self.tts_unconfirmed = False
            self._announce()

    async def mute(self, muted):
        async with self._tts_change:
            if not self._closing:
                await self._set_mute(muted)

    async def _set_mute(self, muted):
        if self.extensions and self.muted != muted:
            self.extensions.note_mute()
        if muted:
            self.muted = True
            if self.controller:
                await self.controller.stop_session_output("mute")
        else:
            await self._attach_tts()
            self.muted = False
        self._announce()

    async def commit(self):
        if self.frontend:
            await self.frontend.commit_on_mute()

    async def interrupt(self):
        if self.controller:
            await self.controller.stop()

    async def _wait_channel_status(self, ready, connected):
        change = asyncio.create_task(self.controller.wait_for_state_change(VoiceState.IDLE))
        connection = asyncio.create_task((ready.disconnected if connected else ready).wait())
        try:
            done, _ = await asyncio.wait((change, connection), return_when=asyncio.FIRST_COMPLETED)
            return change not in done or change.result()
        finally:
            change.cancel()
            connection.cancel()
            await asyncio.gather(change, connection, return_exceptions=True)

    async def _status(self):
        previous = None
        while True:
            state = self.controller.state
            label = STATUS[state]
            if self.external and state == VoiceState.IDLE:
                ready = getattr(self.channel, "ready", None)
                connected = not isinstance(ready, asyncio.Event) or ready.is_set()
                label = "渠道已连接" if connected else "渠道连接中"
            if isinstance(self, ChannelSession):
                self._report_lifecycle()
            if self.frontend and self.frontend.partial_text and state == VoiceState.LISTENING:
                label += " · " + self.frontend.partial_text[-36:]
            if label != previous:
                self.emit("state", text=label)
                previous = label
            await asyncio.sleep(0.08)
            # Partial text and third-party channel readiness can change within
            # one state. Other labels need no polling after the rate limit.
            if self.external and state == VoiceState.IDLE:
                if isinstance(ready, ChannelReady) and not await self._wait_channel_status(ready, connected):
                    return
            elif state != VoiceState.LISTENING:
                if not await self.controller.wait_for_state_change(state):
                    return

    async def interact(self):
        if not self.needs_voice:
            await self.controller.submit_desktop(self.request["text"])
            while self.controller.active_turn:
                if not await self.controller.wait_for_state_change(self.controller.state):
                    break
            if self.output.failure:
                raise RuntimeError(self.output.failure)
            return "回复完成"
        self.mic = self.runtime.microphone(device=self.request.get("input"))
        self.mic.open()
        async for packet in self.mic.frames():
            await self.frontend.feed_pcm(packet)
        return "对话已结束"

    async def run(self):
        status = None
        try:
            await self.prepare()
            status = asyncio.create_task(self._status())
            return await self.interact()
        finally:
            self._closing = True
            self._controllable = False
            if status:
                status.cancel()
                await asyncio.gather(status, return_exceptions=True)
            if self.mic:
                self.mic.close()
            # A transport may disconnect while a panel command is loading a
            # decoder. Collect that change before releasing the session's bank.
            async with self._changes:
                if self.frontend:
                    await self.frontend.close()
                if self.controller:
                    await self.controller.close()
                self.output.controller = None


class _ChannelChange(asyncio.Lock):
    """Report both ends of configuration changes, even if cancelled."""

    def __init__(self, changed):
        super().__init__()
        self.changed = changed

    async def acquire(self):
        await super().acquire()
        self.changed()
        return True

    def release(self):
        super().release()
        self.changed()


class ChannelSession(Conversation):
    external = True

    async def set_channel_asr(self, spec):
        """The main picker replaces both the default and channel selections."""
        async with self._changes, self.runtime.asr_change(spec) as desktop:
            try:
                await self._replace_asr(spec, desktop)
            finally:
                self._announce()

    async def _apply_command(self, turn, patch):
        if not self.realtime and REALTIME_SWITCHES.intersection(patch):
            raise ValueError(REALTIME_ONLY)
        if "asr_engine" not in patch:
            return await super()._apply_command(turn, patch)
        # adjust(), voice commands and !asr already hold _changes. Use the
        # same input fence and release order without changing desktop defaults.
        patch = dict(patch)
        spec = self.request.get("asr_choices", {}).get(patch.pop("asr_engine"))
        if not spec or not getattr(self.channel, "voice_enabled", False):
            raise ValueError("请先在面板配置该识别引擎并启用频道语音。")
        previous = self.request.get("asr") if self.asr is not None else None
        async with self.runtime.asr_change(spec, session_only=True) as desktop:
            try:
                await self._replace_asr(spec, desktop)
                result = await super()._apply_command(turn, patch)
            except Exception:
                # A session command may also change the provider or profile.
                # Restore its old decoder only if the old selection was lost.
                if (not self._closing and not desktop.release_pending("asr")
                        and (self.asr_unloaded or self.request.get("asr") != previous)):
                    await self._replace_asr(previous, desktop)
                raise
            await desktop.unload("asr")
            return result

    async def _replace_asr(self, spec, desktop):
        if self._closing:
            raise RuntimeError("频道连接已变化，请重试语音识别操作。")
        previous = self.frontend
        if previous:
            await previous.pause_if_idle()
            self.frontend = None
        try:
            if previous:
                await previous.close()
            await desktop.replace_asr(spec, peer=self.bank)
            if spec is None:
                self.asr_unloaded = True
                return
            try:
                if not getattr(getattr(self, "channel", None), "voice_enabled", False):
                    # A text-only connection must not pin a desktop model.
                    await self.bank.unload("asr")
                elif self.controller and not previous and not self._closing:
                    await self._start_frontend()
                if self._closing:
                    raise RuntimeError("频道连接已变化，请重试语音识别操作。")
            except BaseException:
                await desktop.replace_asr(None, peer=self.bank)
                raise
            self.request["asr"] = spec
            self.request.setdefault("asr_choices", {})[spec["name"]] = spec
            self.asr_unloaded = False
        except BaseException:
            self.asr_unloaded = "asr" not in self.bank.slots
            raise
        finally:
            # A probe can reject a switch before touching either owner.
            # Resume only if there really is a decoder, old or new.
            current = self.bank.slots.get("asr")
            self.asr = current[2] if current else None
            self.needs_voice = current is not None
            if current and previous and not self._closing:
                previous.start()
                self.frontend = previous

    async def close_engines(self):
        self._closing = True
        async with self._tts_change:
            await self.bank.close()

    def __init__(self, runtime, request, *, access=None):
        super().__init__(runtime, request, access=access)
        self.texts = asyncio.Queue()
        self._recordings = 0
        self._resolving = None
        self._epoch = 0
        self._posts = {}
        self.features = frozenset()
        self._ready = False
        self._receiving = self._handling_input = self._processing_text = self._listening = False
        self._ready_wait = None
        self._frames = []
        self._activity = None
        self._reported = None
        self._revision = 0
        self._changes = _ChannelChange(self._report_lifecycle)
        self._tts_change = _ChannelChange(self._report_lifecycle)
        self._builtin_discord = request.get("channel", {}).get("name") == "discord"
        self._extension_access = self._builtin_discord or request.get("channel_extensions") is True

    def _lifecycle_state(self):
        if self._closing or not self._listening or self._needs_ready and not self._ready:
            return "starting"
        ready = getattr(self.channel, "ready", None)
        if ((isinstance(ready, asyncio.Event) and not ready.is_set())
                or self._activity and not self._activity.online):
            return "reconnecting"
        if (self.controller and self.controller.exit_idle_key is None
                or self._changes.locked() or self._tts_change.locked()
                or self._handling_input or self._processing_text or not self.texts.empty() or self._frames or self._posts
                or self.output.writing or not self.output.queue.empty()
                or self._activity and self._activity.busy):
            return "busy"
        host = self.extensions
        if host and (host.switching or host.turns or host.waiting or host.closed
                     or any(getattr(module, "exit_busy", False) for module in host.active)):
            return "busy"
        return "idle"

    def _report_lifecycle(self):
        try:
            state = self._lifecycle_state()
        except Exception:
            # A broken optional plugin status must not interrupt a call.
            state = "busy"
        if self._reported != state:
            self._reported = state
            self._revision += 1
            self.emit("lifecycle", state=state, revision=self._revision)
        # Receive-only adapters have no controller/status loop. A basic adapter
        # may signal readiness with Event.set() without yielding another event.
        if state == "reconnecting" and not self.controller and not self._ready_wait:
            ready = getattr(self.channel, "ready", None)
            if isinstance(ready, asyncio.Event) and not ready.is_set():
                self._ready_wait = asyncio.create_task(self._relay_ready(ready))

    async def _relay_ready(self, ready):
        await ready.wait()
        self._ready_wait = None
        self._report_lifecycle()

    def _exit_key(self):
        if (self._lifecycle_state() != "idle" or self._receiving or self._resolving or self._attaching
                or self.frontend and self.frontend.input_pending):
            return None
        turn = self.controller.exit_idle_key if self.controller else ()
        ready = getattr(self.channel, "ready", None)
        return self._revision, turn, ready.revision if isinstance(ready, ChannelReady) else None

    async def confirm_idle(self, token, revision):
        before = self._exit_key()
        if before is None or self._revision != revision:
            return False
        # Keep consuming incoming messages, receipts and audio throughout the check.
        if self._activity and not await self.channel._confirm_idle(token):
            return False
        await asyncio.sleep(0)
        return before == self._exit_key()

    async def _events(self):
        async with aclosing(self.channel.events()) as events:
            self._listening = True
            self._report_lifecycle()
            try:
                async for event in events:
                    self._receiving = True
                    self._handling_input = event["type"] in ("text", "reaction", "interrupt", "voice", "commit", "ready")
                    if self._handling_input:
                        self._report_lifecycle()
                    try:
                        yield event
                    finally:
                        self._receiving = self._handling_input = False
                    if event["type"] not in ("audio", "cursor", "buffered"):
                        self._report_lifecycle()
            finally:
                self._listening = False
                self._report_lifecycle()
                if self._ready_wait:
                    self._ready_wait.cancel()
                    await asyncio.gather(self._ready_wait, return_exceptions=True)

    async def run(self):
        from .channel import ChannelOutput

        channel = self.channel = await self.bank.get("channel", self.request["channel"], access=self._access)
        self.output = ChannelOutput(self.runtime, channel)
        self.output.activity = self._report_lifecycle
        if isinstance(getattr(channel, "_activity", None), BridgeActivity):
            self._activity = channel._activity
            self._activity.changed = self._report_lifecycle
        self.agents = {}
        try:
            if not callable(getattr(channel, "events", None)):
                raise ValueError("此渠道只提供发送功能。请在输入框写好文字后点击发送到渠道。")
            spec = self.request["channel"]
            self.features = capabilities(channel, spec["name"])
            self.realtime = getattr(channel, "realtime", True) is not False
            if not self.realtime:
                self.outdoor.enabled = False
                self.outdoor.refresh()
            self._needs_ready = bool(self.features & {"ready", "post", "extensions"})
            self._receive_only = not self.request["agent"].get("name")
            if hasattr(channel, "receive_only"):
                channel.receive_only = self._receive_only
            if self.realtime and hasattr(channel, "barge"):
                channel.barge = self.request.get("barge", True)
            self.profiles = getattr(channel, "profiles", None) or {"channel": ProfileConfig("channel", "channel")}
            self._routes = {p.channel_id for p in self.profiles.values()}
            self._default_channel = next(iter(self.profiles.values())).channel_id
            if "commands" in self.features:
                self.channel_panel = getattr(channel, "panel", None)
            self.agents = {key: Engines() for key in self.profiles}
            self.needs_voice = bool(getattr(channel, "voice_enabled", False) and self.request["asr"].get("name"))
            self.can_play = bool(getattr(channel, "voice_enabled", False) and not self._receive_only)
            self._attachment_source = None if self._builtin_discord else channel
            if not self._receive_only and self._extension_access:
                if "extensions" not in self.features:
                    raise ValueError("该渠道未提供扩展所需的用户验证和投递回执")
                if not self._builtin_discord:
                    validate_audience(channel, self.profiles, spec.get("options", {}), name=spec["name"])
                self.request.setdefault("extensions", {})
                from .extension_host import ExtensionHost
                self.output.extensions = self.extensions = ExtensionHost(self)
            if not self.request["agent"].get("name"):
                self.request["commands"] = False
                if hasattr(channel, "echo"):
                    channel.echo = False
                if not self.needs_voice:
                    if getattr(channel, "voice_enabled", False):
                        self.emit("notice", text="未选择语音识别引擎，仅显示频道消息。")
                    else:
                        return await self._relay()
            return await super().run()
        finally:
            if self.extensions:
                await self.extensions.close()
            for timer in self._posts.values():
                timer.cancel()
            self._posts.clear()
            try:
                await self.output.close()
            finally:
                try:
                    errors = await asyncio.gather(*(group.close() for group in self.agents.values()),
                                                  return_exceptions=True)
                    for error in errors:
                        if isinstance(error, Exception):
                            self.emit("notice", text=f"对话引擎关闭失败。{error}")
                finally:
                    await self.bank.unload("channel")

    async def update_extensions(self, specs):
        async with self._changes:
            host = self.extensions
            if not self._extension_access or not self.request["agent"].get("name"):
                return
            # A revocation can arrive while configure/start is still awaiting the SDK.
            if self.request.get("extensions") == specs and not (host and host.failure):
                return
            self.request["extensions"] = deepcopy(specs)
            if not host or not self.controller:
                return  # prepare() reads the latest snapshot
            await host.reconfigure(specs)
            self.emit("notice", text="陪伴设置已更新。" if specs else "已关闭扩展，频道连接保持不变。")

    async def _relay(self):
        """Allow a channel to be monitored without installing a conversation provider."""
        self.emit("state", text="渠道连接中")
        async with aclosing(self._events()) as events:
            async for event in events:
                if event["type"] == "ready":
                    self._ready = True
                    self.emit("state", text="渠道已连接 · 仅接收")
                if event["type"] == "text":
                    if self._needs_ready and not self._ready:
                        continue
                    if str(event.get("channel") or self._default_channel) not in self._routes:
                        continue
                    text, _, _ = await prepare_attachments(event, "summary")
                    if text:
                        self.emit("transcript", text=text)
                elif event.get("message"):
                    self.emit("notice", text=event["message"])
        return "渠道已断开"

    async def interact(self):
        self.controller.activity_changed = self._report_lifecycle
        self.output.start()
        listener = asyncio.create_task(self._listen())
        texts = asyncio.create_task(self._text_events())
        try:
            done, _ = await asyncio.wait((listener, self.output.writer, texts), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.output.writer.cancel()
            texts.cancel()
            listener.cancel()
            await asyncio.gather(self.output.writer, texts, listener, return_exceptions=True)
        return "渠道已断开"

    async def interrupt(self):
        self._epoch += 1
        channel = getattr(self, "channel", None)
        if getattr(channel, "reply_anchors", False) and hasattr(channel, "cancel_replies"):
            channel.cancel_replies()
        if self._resolving:
            self._resolving.cancel()
        await super().interrupt()

    async def _recording(self, event):
        # Keep the listener free for playback feedback, receipts and !stop.
        # Live RTP can reopen a turn in FINALIZING_ASR, a new recording cannot.
        while self.controller.notice_idle_key is None:
            state = self.controller.state
            if state == VoiceState.IDLE:
                # Reset and deferred text can temporarily fence an idle session.
                await asyncio.sleep(.02)
            elif not await self.controller.wait_for_state_change(state):
                return
        async with self._changes:
            if not self.frontend:
                self.emit("notice", text="未启用语音识别，无法处理收到的语音条。请先选择并加载识别引擎。")
                return
            await self.frontend.feed_recording(event["frames"])
            turn = self.controller.active_turn
            if turn and turn.capture_source == CaptureSource.CHANNEL_VOICE:
                self.output.bind_input(turn, event["id"])

    async def _resolve_input(self, operation):
        self._resolving = asyncio.create_task(operation)
        try:
            return await self._resolving
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self._resolving = None

    async def _text_events(self):
        # File transfers preserve text order but never stall voice packets, feedback or !stop.
        while True:
            self._processing_text = False
            self._report_lifecycle()
            epoch, channel, event = await self.texts.get()
            self._processing_text = True
            if event["type"] == "recording":
                self._recordings -= 1
                if epoch == self._epoch:
                    await self._resolve_input(self._recording(event))
                continue
            if epoch != self._epoch:
                continue
            if not self.request["agent"].get("name"):
                text, _, _ = await prepare_attachments(event, "summary")
                if text:
                    self.emit("transcript", text=text)
                continue
            if not event.get("attachments"):
                body = (event.get("text") or "").strip()
                if not body or (not event.get("forwarded") and await self._channel_command(
                        channel, body, event.get("scope"), reply_to=event.get("id"))):
                    continue
            result = await self._resolve_input(prepare_attachments(
                event, getattr(self.channel, "attachment_mode", "summary"),
                getattr(self.channel, "attachment_folder", ""), self._attachment_source))
            if result is None or epoch != self._epoch:
                continue
            text, paths, warnings = result
            for warning in warnings:
                self.emit("notice", text=warning)
            # A panel reset runs on the control pipe, concurrently with this inbox.
            # Preserve message order while the new driver is starting. Do not hold
            # the transport reader or the stop button behind the message queue.
            async with self._changes:
                if epoch != self._epoch:
                    continue
                self.emit("transcript", text=text)
                turn = await self.controller.submit_text(channel, text, has_attachments=bool(event.get("attachments")),
                                                  attachment_paths=paths, message_id=event.get("id"),
                                                  quoted_reply_id=event.get("reply_id"),
                                                  authored=event.get("text") or "", forwarded=bool(event.get("forwarded")),
                                                  owner_direct="owner" in self.features
                                                  and not event.get("scope") and not event.get("forwarded"))
                self.output.bind_input(turn, event.get("id"))

    def _post_result(self, key, delivered=False, text="渠道未确认送达，请核对原频道后再决定是否重发。"):
        timer = self._posts.pop(key, None)
        if timer is not None:
            timer.cancel()
            self.emit("post", delivered=delivered, post_id=key, text=text)
            self._report_lifecycle()

    def _can_post(self):
        ready = getattr(self.channel, "ready", None)
        return bool("post" in self.features and self._ready and self._default_channel
                    and not self._receive_only and getattr(self.channel, "text_enabled", True)
                    and (ready is None or ready.is_set()))

    def post(self, key, text):
        if not self.controller or not self._can_post() or not text.strip():
            self.emit("post", delivered=False, post_id=key, text="当前渠道未启用文字发送。")
            return
        if key in self._posts:
            return
        self._posts[key] = asyncio.get_running_loop().call_later(60, self._post_result, key)
        self.output.enqueue(dict(type="text", channel=self._default_channel, text=text, id=key))
        self._report_lifecycle()

    async def _listen(self):
        async with aclosing(self._events()) as events:
            async for event in events:
                kind = event["type"]
                # Basic v1 transports may lack a handshake. For advanced channels
                # discard early input until the adapter has verified its audience.
                if not self._ready and kind != "ready":
                    if self._needs_ready:
                        if kind != "notice":
                            continue
                    elif not self._controllable:
                        self._controllable = True
                        self._announce()
                channel = str(event.get("channel") or self._default_channel)
                if kind in ("text", "reaction") and channel not in self._routes:
                    continue
                if (kind == "text" and "commands" in self.features and not event.get("forwarded")
                        and not event.get("attachments") and not event.get("scope")
                        and (event.get("text") or "").strip().casefold() in ("!stop", "！stop")
                        and not self._receive_only):
                    kind = "interrupt"
                if self.extensions:
                    if self.extensions.receive(event):
                        continue
                    if kind in ("text", "reaction", "interrupt"):
                        self.extensions.activity(channel, owner=kind == "text")
                    elif kind == "voice":
                        self.extensions.note_voice(bool(event.get("active")), event.get("voiceReason"))
                if kind == "text":
                    self.texts.put_nowait((self._epoch, channel, event))
                elif kind == "sent":
                    self._post_result(event.get("id"), True, "已发送到默认文字频道")
                elif kind == "notice":
                    reason = event.get("message") or "渠道提示"
                    if event.get("failed") and event.get("id") in self._posts:
                        self._post_result(event.get("id"), False, reason)
                    else:
                        self.emit("notice", text=reason)
                elif kind == "ready":
                    self._controllable = True
                    self._announce()
                    self._ready = True
                    self.emit("ready_channel", can_post=self._can_post())
                    if self.extensions:
                        self.extensions.ready()
                    await self.output.feedback(event)
                elif kind == "voice":
                    if not event.get("active"):
                        if self.frontend:
                            await self.frontend.close()
                        turn = self.controller.active_turn
                        if turn and not await self.controller.stop_channel_audio(turn, "disconnected"):
                            if turn.capture_source == CaptureSource.CHANNEL_VOICE:
                                await self.controller.stop(turn_id=turn.turn_id, gen_id=turn.playback_gen_id)
                    elif self.frontend:
                        self.frontend.start()
                        self.frontend.refresh_outdoor()
                    if event.get("message"):
                        self.emit("notice", text=event["message"])
                elif kind in ("audio", "commit") and event.get("recorded"):
                    if kind == "audio":
                        self._frames.append(event["pcm"])
                        continue
                    if not self.frontend:
                        self.emit("notice", text="未启用语音识别，无法处理收到的语音条。请先选择并加载识别引擎。")
                    elif self._recordings >= 32:
                        self.emit("notice", text="语音条排队已满，请稍后重发。")
                    elif self._frames:
                        self._recordings += 1
                        self.texts.put_nowait((self._epoch, channel, dict(type="recording", frames=self._frames, id=event["id"])))
                    self._frames = []
                elif kind in ("audio", "commit"):
                    if kind == "commit":
                        await self.commit()
                    elif self.frontend and _channel_audio(self.channel):
                        await self.frontend.feed_pcm(event["pcm"])
                    if event.get("id") and getattr(self.channel, "reply_anchors", False):
                        turn = self.controller.active_turn
                        if turn and turn.capture_source == CaptureSource.CHANNEL_VOICE:
                            self.output.bind_input(turn, event["id"])
                elif kind == "interrupt":
                    await self.interrupt()
                elif kind == "reaction":
                    await self.controller.record_reaction(channel, event["emoji"], event.get("excerpt", ""))
                else:
                    await self.output.feedback(event)

    def _panel(self, channel, *, reply_to=None):
        # Components operate on the selection displayed in the card. Text
        # commands continue to address the channel the user typed them in.
        scope = self._selection()
        selected = scope["profile"]
        origin = next(p.profile_id for p in self.profiles.values() if p.channel_id == channel)
        spec = self.agent_specs[selected]
        options = spec.get("options", {})
        configurable = spec["name"] in ("cli", "chat_api")
        labels = {key: p.label or key for key, p in self.profiles.items()}
        names = [options.get("model", ""), *options.get("models", "").splitlines()]
        names += [line.partition("=")[2] for line in options.get("model_aliases", "").splitlines()]
        models = list(dict.fromkeys(x.strip() for x in names if x.strip())) if configurable else []
        providers = list(PROVIDERS) if spec["name"] == "cli" else []
        presets = self.channel_panel.titles if providers and self.channel_panel else {}
        active = "" if self.asr_unloaded else self.request["asr"]["name"]
        summary = " · ".join((labels[selected], scope["provider"] or spec["name"],
                              options.get("model") or "默认模型", options.get("effort") or "默认思考",
                              active or "未启用识别"))
        if self.channel_panel and self.channel_panel.shared:
            summary += "\n模型和后端共用，思考等级按频道记住。"
        if self.tts_unconfirmed:
            summary += "\n语音合成卸载未确认，已暂停播报。"
        other = ""
        if origin != selected:
            local = self.agent_specs[origin].get("options", {})
            other = " · ".join((labels[origin], local.get("model") or "默认模型", local.get("effort") or "默认思考"))
            summary += "\n发令频道 · " + other
        from .plugins import label
        state = dict(agent=spec["name"], shared=bool(self.channel_panel and self.channel_panel.shared),
                     voice=bool(getattr(self.channel, "voice_enabled", False)),
                     realtime=self.realtime,
                     listening=self.frontend is not None, muted=self.muted or self.tts_unloaded, origin=other,
                     asrLabel=label("asr", active) if active else "",
                     synthesizer=label("tts", self.request["tts"]["name"]) if self.tts else "",
                     outdoor=self.frontend.outdoor_status() if self.frontend else None)
        if "panel" not in self.features:
            self.output.enqueue(dict(type="text", channel=channel, text=summary), reply_to=reply_to)
            return
        self.output.enqueue(dict(type="panel", channel=channel, text=summary, scope=scope, state=state,
                                 profiles=list(self.profiles), labels=labels, models=models, providers=providers,
                                 asr=list(self.request.get("asr_choices", {})),
                                 efforts=list(EFFORTS) if configurable else [],
                                 presets=list(presets), presetLabels=presets,
                                 selected=dict(profiles=selected, providers=scope["provider"], asr=active,
                                               models=options.get("model", ""), efforts=options.get("effort", "")),
                                 outdoor=self.outdoor.enabled, barge=self.realtime and self.request.get("barge", True)))

    def _setting(self, name, value):
        command = name.casefold()
        lower = value.casefold()
        if command in ("bargein", "outdoor") and lower in ("", "on", "off", "toggle", "开", "关"):
            barge = command == "bargein"
            current = self.request.get("barge", True) if barge else self.outdoor.enabled
            enabled = not current if lower in ("", "toggle") else lower in ("on", "开")
            return {"barge" if barge else "outdoor_enabled": enabled}
        if command in ("new", "reset"):
            return {"new_session": True}
        if command == "channel" and value in self.profiles:
            return {"profile_id": value}
        if command == "provider" and provider_name(value) in PROVIDERS:
            return {"provider": provider_name(value)}
        if command == "effort" and lower in EFFORTS:
            return {"effort": lower}
        if command == "model" and value:
            return {"model": "" if lower in ("default", "默认") else value}
        if command == "asr":
            choices = self.request.get("asr_choices", {})
            key = asr_name(value, choices, aliases=self._asr_aliases)
            if key in choices:
                return {"asr_engine": key}
        if not value and name in self.profiles:
            return {"profile_id": name}
        panel = self.channel_panel
        if panel:
            if not value and command in panel.aliases:
                return {"profile_id": panel.aliases[command]}
            if preset := panel.shortcut(command, value):
                return preset
            if command in panel.presets or command in panel.aliases:
                return {}
        if command in ("channel", "bargein", "outdoor", "model", "provider", "effort", "asr", "preset"):
            return {}
        return None

    async def _channel_command(self, channel, text, scope=None, *, reply_to=None):
        if not text.startswith(("!", "！")) or "commands" not in self.features:
            return False
        parts = text[1:].split(maxsplit=1)
        if not parts:
            return False
        name, value = parts[0], parts[1].strip() if len(parts) > 1 else ""
        origin = next((p for p in self.profiles.values() if p.channel_id == channel), None)
        if not origin:
            return True
        async with self._changes:
            if name.casefold() in ("panel", "status") or (scope is not None and scope != self._selection()):
                self._panel(channel, reply_to=reply_to)
                return True
            if not self.realtime and name.casefold() in ("bargein", "outdoor"):
                self.output.enqueue(dict(type="text", channel=channel, text=REALTIME_ONLY), reply_to=reply_to)
                return True
            patch = self._setting(name, value)
            if patch is None and scope is None:
                return False
            if not patch:
                self.output.enqueue(dict(type="text", channel=channel, text="未识别该选项，请使用 !panel 查看可用设置。"),
                                    reply_to=reply_to)
                return True
            target = self.profiles[scope["profile"]] if scope is not None else origin
            turn = TurnEnvelope("control", 0, CaptureSource.CHANNEL_TEXT, target.profile_id,
                                target.channel_id, PlaybackSink.NONE)
            try:
                spec = self.agent_specs[target.profile_id]
                if patch.keys() & {"model", "effort"} and spec["name"] not in ("cli", "chat_api"):
                    raise ValueError("该引擎未提供模型选择。")
                if patch.get("model") == "" and spec["name"] == "chat_api":
                    raise ValueError("请填写模型 ID。")
                await self._change_setting(turn, patch)
                self._announce()
            except Exception as error:
                self.emit("notice", text=str(error))
                self.output.enqueue(dict(type="text", channel=channel, text="设置未完成，请检查 Voice 面板。"),
                                    reply_to=reply_to)
                return True
            self._panel(channel, reply_to=reply_to)
        return True
