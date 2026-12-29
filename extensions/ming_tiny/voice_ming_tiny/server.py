"""Standalone loopback HTTP streaming server for Ming-3.0-tts-tiny (runs in CUDA venv)."""
from __future__ import annotations

import argparse
from collections import OrderedDict
from contextlib import nullcontext
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from typing import Any
import wave

import numpy as np

if __package__:
    from .tuning import warmup_choices
else:
    # Embedded Python's ._pth need not include the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from tuning import warmup_choices
    finally:
        sys.path.pop(0)


# StreamingLinearUpsample holds one block for the following block's
# lookahead. With the default six-step blocks that costs twelve steps
# before any samples can leave the decoder. Prime it with 4 + 2 instead
# (about 290 ms of PCM after ISTFT). Grow refills gradually so a single
# six-step inference cannot immediately empty the initial playback buffer.
_OPENING_BLOCKS = (4, 2, 2, 2, 2, 3, 3, 3, 4, 4, 4, 5)
_STEP_SECONDS = 0.080


def _speech_decoder(lm):
    """Only the reference Ming backbone without MTP exposes the exact final TTS state."""
    if getattr(lm, "num_nextn_predict_layers", None) == 0 and callable(getattr(lm, "get_decoder", None)):
        try:
            from ming_tiny.modeling_bailing_moe_v3 import BailingMoeV3ForCausalLM
        except ImportError:
            return None
        if type(lm) is BailingMoeV3ForCausalLM:
            return lm.get_decoder()
    return None


def _error_code(error: Exception) -> str:
    """Only report known categories. SDK exception text can include user input and paths."""
    for kind in (FileNotFoundError, PermissionError, ImportError, MemoryError, ValueError, FloatingPointError):
        if isinstance(error, kind):
            return kind.__name__
    if type(error).__name__ == "OutOfMemoryError":
        return "MemoryError"
    return "RuntimeError"


def _pcm16_bytes(samples: np.ndarray) -> bytes:
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if not arr.size:
        return b""
    scaled = arr * 32768.0
    np.rint(scaled, out=scaled)
    np.clip(scaled, -32768, 32767, out=scaled)
    return scaled.astype("<i2").tobytes()


def _wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", ""))
        wf.writeframes(pcm)
    return buf.getvalue()


class MingRunner:
    """Owns the loaded Ming-3.0-tts-tiny model, reference caches, streaming decode and cancel."""

    def __init__(
        self,
        model_dir: str,
        upstream_dir: str,
        *,
        device: str = "cuda:0",
        compile_flow: bool = True,
        optimize: bool = True,
        warmup_ref_audio: str = "",
        warmup_ref_text: str = "",
        warmup_speaker_audio: str = "",
        warmup_instruction: str = "",
        warmup_mode: str = "",
        warmup_target_language: str = "Chinese",
    ) -> None:
        self.model_dir = str(Path(model_dir).expanduser().resolve())
        self.upstream_dir = str(Path(upstream_dir).expanduser().resolve())
        self.device = device
        self.compile_flow = bool(compile_flow)
        self.optimize = bool(optimize)
        self.warmup_ref_audio = str(warmup_ref_audio or "").strip()
        self.warmup_ref_text = str(warmup_ref_text or "").strip()
        self.warmup_speaker_audio = str(warmup_speaker_audio or "").strip()
        self.warmup_instruction = str(warmup_instruction or "").strip()
        self.warmup_mode = warmup_mode
        self.warmup_target_language = warmup_target_language
        self.sample_rate = 44_100
        self.ready = False
        self.load_error: str | None = None
        self.stage = "starting"
        self._started = self._changed = time.perf_counter()

        self._gpu_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_request_id: str | None = None

        self._spk_cache: OrderedDict[str, tuple[int, Any]] = OrderedDict()
        self._latent_cache: OrderedDict[str, tuple[int, Any]] = OrderedDict()

        self.tts = None
        self.engine = None
        self.model = None
        self._torch = None

    def _stage(self, name):
        now = time.perf_counter()
        print(f"[ming-tiny] stage={self.stage} duration={now - self._changed:.2f}s "
              f"elapsed={now - self._started:.2f}s next={name}", file=sys.stderr, flush=True)
        self._changed = now
        self.stage = name

    def _load_quantized(self, loader):
        def load():
            return loader(
                self.model_dir,
                device=self.device,
                text_normalization=False,
                optimize=self.optimize,
                compile_flow=self.compile_flow,
            )

        try:
            return load()
        except Exception as err:
            if not self.compile_flow or _error_code(err) in {
                "FileNotFoundError", "PermissionError", "MemoryError"
            }:
                raise
            print(
                f"[ming-tiny] compile_flow=True failed ({_error_code(err)}); falling back to compile_flow=False",
                file=sys.stderr,
                flush=True,
            )
            self.compile_flow = False
            self._stage("retry")
        # Leave the exception scope first. Its traceback can keep the failed
        # model (including CUDA graphs and their weights) live through a retry.
        gc.collect()
        self._torch.cuda.empty_cache()
        return load()

    def load(self) -> None:
        self._stage("imports")
        os.environ["MING_TINY_UPSTREAM_DIR"] = self.upstream_dir
        os.environ.setdefault("BAILING_KDA_FUSED_RECURRENT", "0")
        os.environ.setdefault("BAILING_MLA_ATTN", "sdpa")
        os.environ.setdefault("MING_TINY_AUDIO_VAE_ATTN", "sdpa")
        os.environ.setdefault("FLA_USE_CUDA_KDA_FWD", "0")
        os.environ.setdefault("FLA_USE_CUDA_KDA_BWD", "0")

        for p in (self.model_dir, self.upstream_dir):
            if p not in sys.path:
                sys.path.insert(0, p)

        import torch

        self._torch = torch
        manifest = Path(self.model_dir) / "quant_manifest.json"
        if manifest.is_file():
            from quant_runtime import load_quantized_ming_tiny

            self._stage("weights")
            self.tts = self._load_quantized(load_quantized_ming_tiny)
        else:
            from ming_tiny.api import MingTinyTTS

            self._stage("weights")
            self.tts = MingTinyTTS.from_pretrained(
                self.model_dir,
                device=self.device,
                text_normalization=False,
            )

        self.engine = self.tts.engine
        self.model = self.engine.model
        self.sample_rate = int(self.tts.sample_rate)

        # Warmup CUDA graphs / Triton kernels once at startup if CUDA is active.
        if self.device.startswith("cuda") and torch.cuda.is_available():
            self._stage("warmup")
            restored = warmup_choices(torch, self.device)
            if not self._warmup():
                raise RuntimeError("Ming warmup produced no audio")
            saved = warmup_choices(torch, self.device, save=True)
            print(f"[ming-tiny] tuning restored={restored} saved={saved}", file=sys.stderr, flush=True)

        self._stage("ready")
        self.ready = True

    def _warmup(self) -> bool:
        torch = self._torch
        t0 = time.perf_counter()
        cancel_ev = threading.Event()
        has_ref = bool(self.warmup_ref_audio and Path(self.warmup_ref_audio).is_file())
        speaker = self.warmup_speaker_audio
        # Standalone launches have no explicit mode. A managed clone must
        # exercise its actual route even if the WAV vanished during loading.
        if self.warmup_mode in ("hybrid", "paralinguistic") and not has_ref:
            raise FileNotFoundError("Missing clone reference")
        mode = (self.warmup_mode or "hybrid") if has_ref and self.warmup_ref_text else "freeform"
        payload = {
            "text": "Hello." if self.warmup_target_language == "English" else "你好。",
            "mode": mode,
            "ref_audio": self.warmup_ref_audio if has_ref else "",
            "ref_text": self.warmup_ref_text if has_ref else "",
            "speaker_ref_audio": speaker if speaker and Path(speaker).is_file() else "",
            "target_language": self.warmup_target_language,
            "instruction": self.warmup_instruction or (
                "Speaking instruction: Speak in this style: natural conversational voice."
            ),
            "seed": 1234,
            "cfg_scale": 2.0,
            "flow_steps": 12,
            "sigma": 0.25,
            "temperature": 0.22,
            "max_decode_steps": 16,
            "min_decode_steps": 13,
            "stream_chunk_steps": 6,
        }
        produced = False
        for block in self.stream_pcm44k(payload, cancel_ev):
            produced |= bool(block)
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        print(f"[ming-tiny] warmup finished in {time.perf_counter() - t0:.2f}s", file=sys.stderr, flush=True)
        return produced

    def _ref_key(self, ref_audio: str) -> tuple[str, int]:
        path = Path(ref_audio).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError("参考音频文件不存在")
        return str(path), path.stat().st_mtime_ns

    def _reference(self, cache, ref_audio, prepare):
        # Serialized by _gpu_lock. Replacing a file supersedes its previous
        # entry, and alternating voices must not evict the entire working set.
        path, modified = self._ref_key(ref_audio)
        cached = cache.get(path)
        if cached is None or cached[0] != modified:
            value = prepare(path)
            if value is None:
                return None
            cached = cache[path] = (modified, value)
        cache.move_to_end(path)
        if len(cache) > 8:
            cache.popitem(last=False)
        return cached[1]

    def _encode_prompt(self, path):
        # The encoded latent is all that future requests need. In particular,
        # a failed encode must not leave a full waveform cached.
        wav = self.engine.extract_prompt_waveform(path)
        torch = self._torch
        audio_dev = next(self.model.parameters()).device
        waveform_len = torch.tensor([wav.shape[-1]], device=audio_dev, dtype=torch.long)
        # Seed deterministically so cached latent matches reference behavior.
        gen = torch.Generator(device="cpu")
        gen.manual_seed(1234)
        latent, _ = self.model.audio.encode_latent(wav, waveform_len, generator=gen)
        if not torch.isfinite(latent).all():
            raise FloatingPointError("AudioVAE prompt latent contains NaN or Inf")
        return latent, latent.shape[1]

    def register_cancel(self, request_id: str) -> threading.Event:
        ev = threading.Event()
        with self._cancel_lock:
            self._cancel_events[request_id] = ev
            self._active_request_id = request_id
        return ev

    def unregister_cancel(self, request_id: str) -> None:
        with self._cancel_lock:
            self._cancel_events.pop(request_id, None)
            if self._active_request_id == request_id:
                self._active_request_id = None

    def cancel(self, request_id: str | None = None) -> bool:
        with self._cancel_lock:
            if request_id:
                ev = self._cancel_events.get(request_id)
                if ev is not None:
                    ev.set()
                    return True
                return False
            if self._active_request_id and self._active_request_id in self._cancel_events:
                self._cancel_events[self._active_request_id].set()
                return True
            return False

    def _decode_vae_chunk(self, latents_chunk, *, kv, state, last_chunk: bool, autocast_ctx):
        audio_mod = self.model.audio
        inner = getattr(audio_mod, "audio", audio_mod)
        decoder_on_cpu = bool(getattr(audio_mod, "decoder_on_cpu", False))
        torch = self._torch
        if decoder_on_cpu:
            with torch.autocast(device_type="cuda", enabled=False):
                lat_cpu = latents_chunk.detach().to(device="cpu", dtype=torch.float32)
                wav, state, kv = inner.decode(
                    lat_cpu, past_key_values=kv, use_cache=True, stream_state=state, last_chunk=last_chunk
                )
        else:
            with autocast_ctx():
                wav, state, kv = inner.decode(
                    latents_chunk, past_key_values=kv, use_cache=True, stream_state=state, last_chunk=last_chunk
                )
        return wav.detach().float().cpu().squeeze().numpy(), state, kv

    def stream_pcm44k(self, payload: dict[str, Any], cancel_event: threading.Event):
        """Yield 44.1 kHz mono s16le PCM byte chunks incrementally with step-level cancellation."""
        torch = self._torch
        from ming_tiny.inference import seed_everything
        from ming_tiny.prompt_contract import (
            BASE_PROTOCOL,
            NATIVE_FP32_SAMPLING,
            OLD_SHIFT_DECODE_ALIGNMENT,
            decode_alignment,
            prompt_format,
            sampling_contract,
        )

        text = str(payload.get("text", "")).strip()
        if not text:
            raise ValueError("合成文本不能为空")

        mode = str(payload.get("mode", "hybrid")).strip().lower()
        ref_audio = str(payload.get("ref_audio", "") or "").strip()
        ref_text = str(payload.get("ref_text", "") or "").strip()
        speaker_ref_audio = str(payload.get("speaker_ref_audio", "") or "").strip() or ref_audio
        target_language = str(payload.get("target_language", "Chinese") or "Chinese").strip()
        instruction = payload.get("instruction")
        if isinstance(instruction, str):
            instruction = instruction.strip() or None
        seed = int(payload.get("seed", 1234))
        cfg_scale = float(payload.get("cfg_scale", 2.0))
        temperature = float(payload.get("temperature", 0.22))
        sigma = float(payload.get("sigma", 0.25))
        flow_steps = int(payload.get("flow_steps", 12))
        stop_threshold = float(payload.get("stop_threshold", 0.5))
        max_decode_steps = int(payload.get("max_decode_steps", 250))
        min_decode_steps = int(payload.get("min_decode_steps", 13))
        stream_chunk_steps = max(0, int(payload.get("stream_chunk_steps", 6)))

        if mode in ("hybrid", "paralinguistic", "seed") and not (ref_audio and ref_text):
            raise ValueError("hybrid/paralinguistic 模式需要同时提供参考音频和参考逐字稿")
        use_prompt_latent = mode in ("hybrid", "paralinguistic", "seed")
        use_instruction = mode in ("hybrid", "freeform") and bool(instruction)
        use_speaker = bool(speaker_ref_audio)

        with self._gpu_lock, torch.inference_mode():
            if cancel_event.is_set():
                return

            seed_everything(seed)
            model = self.model
            tokenizer = self.engine.tokenizer
            tts_cfg = model.config.tts_config
            device = next(model.parameters()).device
            dtype = next(model.parameters()).dtype

            is_base_protocol = prompt_format(tts_cfg) == BASE_PROTOCOL
            native_fp32_sampling = sampling_contract(tts_cfg) == NATIVE_FP32_SAMPLING
            old_shift_decode = decode_alignment(tts_cfg) == OLD_SHIFT_DECODE_ALIGNMENT

            patch_size = int(tts_cfg["patch_size"])
            history_size = int(tts_cfg["history_size"])
            latent_dim = int(tts_cfg["latent_dim"])

            autocast_ctx = (
                (lambda: torch.autocast(device_type="cuda", dtype=dtype))
                if device.type == "cuda"
                else nullcontext
            )

            if self.stage == "warmup" and (use_speaker or use_prompt_latent):
                self._stage("reference")
            spk_emb = (self._reference(self._spk_cache, speaker_ref_audio, self.engine.extract_speaker_embedding)
                       if use_speaker else None)
            prompt_latent = None
            prompt_latent_steps = 0
            prompt_latent_tokens = 0
            prompt_hidden = None

            if use_prompt_latent:
                prompt_latent, prompt_latent_steps = self._reference(self._latent_cache, ref_audio, self._encode_prompt)
                prompt_latent_tokens = prompt_latent_steps // patch_size
                grouped = prompt_latent.reshape(-1, patch_size, latent_dim)
                with autocast_ctx():
                    prompt_hidden = model.linear_proj_audio(grouped).reshape(1, prompt_latent_tokens, -1)

            include_lang = use_prompt_latent
            input_ids, speaker_position = model.build_tts_prompt_ids(
                tokenizer,
                text,
                instruction=instruction if use_instruction else None,
                prompt_text=ref_text if use_prompt_latent else None,
                prompt_latent_tokens=prompt_latent_tokens,
                speaker_slot=True,
                assistant_instruction=True,
                target_language=target_language if include_lang else None,
                include_target_language=include_lang,
            )
            input_ids = input_ids.to(device)
            current_embeds = model.get_input_embeddings()(input_ids)

            if prompt_hidden is not None:
                prompt_start = input_ids.shape[1] - prompt_latent_tokens
                current_embeds[:, prompt_start:, :] = prompt_hidden.to(dtype=current_embeds.dtype)
                del prompt_hidden

            if speaker_position is not None:
                if spk_emb is None:
                    current_embeds[:, speaker_position, :].zero_()
                else:
                    se = spk_emb.to(device=device, dtype=dtype)
                    if se.ndim == 1:
                        se = se.unsqueeze(0)
                    current_embeds[:, speaker_position, :] = model.spk_head(se)

            latent_history = torch.zeros(
                1,
                history_size,
                latent_dim,
                device=device,
                dtype=torch.float32 if native_fp32_sampling else dtype,
            )
            if prompt_latent is not None:
                hist_prompt = prompt_latent.to(device=device, dtype=latent_history.dtype)
                if prompt_latent_steps >= history_size:
                    latent_history.copy_(hist_prompt[:, -history_size:, :])
                else:
                    latent_history[:, -prompt_latent_steps:, :] = hist_prompt

            generator = None
            if not native_fp32_sampling:
                generator = torch.Generator(device=device)
                generator.manual_seed(seed)

            past_key_values = None
            offset = 0
            generated_steps = 0
            pending_stream: list[Any] = []
            quick_start = stream_chunk_steps == 6 and device.type == "cuda"
            opening = iter(_OPENING_BLOCKS if quick_start else ())
            block_steps = next(opening, stream_chunk_steps)
            initial_pcm = b""
            started_at = time.perf_counter()
            vae_kv = None
            vae_state = (None, None, None)

            # Ming consumes the final normalized hidden state, not vocabulary
            # logits. Keep the full forward for unknown loaders and MTP models.
            decoder = _speech_decoder(model.model)
            if self.stage in ("warmup", "reference"):
                self._stage("prefill")
            forward = model.model if decoder is None else decoder
            if is_base_protocol:
                attention_mask = torch.ones(input_ids.shape, device=device)
                position_ids = (attention_mask.cumsum(-1) - 1).masked_fill_(attention_mask == 0, 1)

            with autocast_ctx():
                for _ in range(max_decode_steps):
                    if cancel_event.is_set():
                        return
                    current_length = current_embeds.shape[1]
                    if is_base_protocol:
                        outputs = forward(
                            attention_mask=attention_mask,
                            position_ids=position_ids,
                            inputs_embeds=current_embeds,
                            past_key_values=past_key_values,
                            use_cache=True,
                            output_hidden_states=decoder is None,
                            return_dict=True,
                        )
                    else:
                        cache_position = torch.arange(
                            offset, offset + current_length, device=device, dtype=torch.long
                        )
                        position_ids = cache_position.unsqueeze(0)
                        outputs = forward(
                            inputs_embeds=current_embeds,
                            position_ids=position_ids,
                            cache_position=cache_position,
                            past_key_values=past_key_values,
                            use_cache=True,
                            output_hidden_states=decoder is None,
                            return_dict=True,
                        )
                    hidden = (outputs.hidden_states[-1] if decoder is None else outputs.last_hidden_state)[:, -1:, :]
                    past_key_values = outputs.past_key_values
                    del outputs
                    # Reading a CUDA scalar synchronizes the CPU. Before the
                    # minimum duration this probability cannot affect output.
                    if not old_shift_decode and generated_steps >= min_decode_steps:
                        stop_p = model.stop_head(hidden).softmax(dim=-1)[0, 0, 1].float().item()
                        if stop_p > stop_threshold:
                            break

                    if generated_steps == 0 and self.stage == "prefill":
                        self._stage("flow")
                    sampled = model.flowloss.sample(
                        hidden,
                        latent_history,
                        cfg=cfg_scale,
                        patch_size=patch_size,
                        sigma=sigma,
                        temperature=temperature,
                        steps=flow_steps,
                        generator=generator,
                        noise_dtype=torch.float32 if native_fp32_sampling else dtype,
                        initial_noise_on_cpu=native_fp32_sampling,
                    )
                    if isinstance(sampled, tuple):
                        sampled = sampled[0]
                    generated_steps += 1
                    if generated_steps == 1 and self.stage == "flow":
                        self._stage("decode")
                    pending_stream.append(sampled)

                    offset += current_length
                    current_embeds = model.linear_proj_audio(sampled)
                    if history_size == patch_size:
                        latent_history.copy_(sampled)
                    else:
                        latent_history[:, :-patch_size, :] = latent_history[:, patch_size:, :].clone()
                        latent_history[:, -patch_size:, :] = sampled

                    if is_base_protocol:
                        position_ids = (position_ids[0][-1] + 1).view(1, -1)
                        attention_mask = torch.ones(current_embeds.shape[0], 1, device=current_embeds.device)

                    if old_shift_decode and generated_steps >= min_decode_steps:
                        stop_p = model.stop_head(hidden).softmax(dim=-1)[0, 0, 1].float().item()
                        if stop_p > stop_threshold:
                            break

                    # Always leave material for last_chunk=True to flush the
                    # ISTFT tail. Old-shift has already tested the stop head.
                    # Unshifted can stop before the next sample once minimum
                    # length is reached, so only then hold one extra step.
                    may_end = generated_steps >= max_decode_steps or (
                        not old_shift_decode and generated_steps >= min_decode_steps
                    )
                    available = len(pending_stream) - int(may_end)
                    if block_steps and available >= block_steps:
                        chunk_latents = torch.cat(pending_stream[:block_steps], dim=1)
                        del pending_stream[:block_steps]
                        block_steps = next(opening, stream_chunk_steps)
                        wav_np, vae_state, vae_kv = self._decode_vae_chunk(
                            chunk_latents, kv=vae_kv, state=vae_state, last_chunk=False, autocast_ctx=autocast_ctx
                        )
                        del chunk_latents
                        if cancel_event.is_set():
                            return
                        pcm = _pcm16_bytes(wav_np)
                        if pcm:
                            if quick_start:
                                quick_start = False
                                if time.perf_counter() - started_at > generated_steps * _STEP_SECONDS:
                                    # Even before playback speed-up, generation is
                                    # falling behind real time. Restore the normal
                                    # six-step reserve and avoid extra decoder calls.
                                    initial_pcm = pcm
                                    opening = iter(())
                                    block_steps = stream_chunk_steps
                                    continue
                            yield initial_pcm + pcm
                            initial_pcm = b""

            if cancel_event.is_set():
                return
            if not generated_steps:
                raise RuntimeError("Ming-3.0-tts-tiny 未生成任何音频帧")

            # The speech backbone is done. Do not keep its KV cache allocated
            # while the VAE decodes a potentially long final waveform.
            del past_key_values, current_embeds, hidden
            tail_latents = torch.cat(pending_stream, dim=1)
            pending_stream.clear()
            if stream_chunk_steps > 0:
                wav_np, vae_state, vae_kv = self._decode_vae_chunk(
                    tail_latents, kv=vae_kv, state=vae_state, last_chunk=True, autocast_ctx=autocast_ctx
                )
                pcm = initial_pcm + _pcm16_bytes(wav_np)
            else:
                with autocast_ctx():
                    wav_t = model.audio.infer_from_latent(tail_latents).float()
                pcm = _pcm16_bytes(wav_t.detach().cpu().squeeze().numpy())
            if pcm and not cancel_event.is_set():
                yield pcm


def make_handler(runner: MingRunner, shutdown_event: threading.Event, *, instance: str = "", token: str = ""):
    if bool(instance) != bool(token):
        raise ValueError("Incomplete managed session")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep stdout/stderr clean; only errors are logged explicitly.
            pass

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _early_reply(self, status: int, data: dict[str, Any]) -> None:
            """Reply without parsing a POST, then allow an in-flight body to finish."""
            self._send_json(status, data)
            # On Windows closing a socket with unread incoming data can reset
            # it before the client sees our status. Never wait indefinitely or
            # allocate a buffer based on an untrusted Content-Length.
            try:
                remaining = int(self.headers.get("Content-Length", "0"))
                deadline = time.monotonic() + 0.25
                while 0 < remaining <= 64 * 1024:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        break
                    self.connection.settimeout(timeout)
                    chunk = self.rfile.read1(min(remaining, 8192))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except (OSError, ValueError):
                pass  # The reply is already sent and this connection is closing.

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected an object")
            return data

        def do_GET(self) -> None:
            if self.path == "/health":
                stage = getattr(runner, "stage", "")
                if runner.load_error:
                    self._send_json(500, {"ok": False, "ready": False, "error": runner.load_error,
                                          "stage": stage})
                else:
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "ready": runner.ready,
                            "stage": stage,
                            "sample_rate": runner.sample_rate,
                            "compile_flow": runner.compile_flow,
                            **({"instance": instance} if instance else {}),
                        },
                    )
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            # Local browser pages are never Voice clients. Managed children
            # additionally require the per-launch credential from the parent.
            if ("Origin" in self.headers or "Sec-Fetch-Site" in self.headers
                    or self.headers.get_content_type() != "application/json"
                    or (token and not secrets.compare_digest(
                        self.headers.get("Authorization", "").encode("latin-1"), ("Bearer " + token).encode("ascii")))):
                self._early_reply(403, {"ok": False, "error": "Forbidden"})
                return
            if self.path == "/shutdown":
                self._early_reply(200, {"ok": True})
                shutdown_event.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if self.path == "/cancel":
                try:
                    data = self._read_json()
                except Exception:
                    self._send_json(400, {"ok": False, "error": "ValueError"})
                    return
                cancelled = runner.cancel(data.get("request_id"))
                self._send_json(200, {"ok": True, "cancelled": cancelled})
                return

            if self.path in ("/synthesize_stream", "/synthesize"):
                if not runner.ready:
                    self._early_reply(503, {"ok": False, "error": runner.load_error or "模型仍在加载中"})
                    return
                try:
                    payload = self._read_json()
                except Exception:
                    self._send_json(400, {"ok": False, "error": "ValueError"})
                    return

                req_id = str(payload.get("request_id") or f"req-{time.monotonic_ns()}")
                cancel_event = runner.register_cancel(req_id)
                headers_sent = False
                try:
                    if self.path == "/synthesize":
                        payload = dict(payload, stream_chunk_steps=0)
                        parts = list(runner.stream_pcm44k(payload, cancel_event))
                        if cancel_event.is_set():
                            self._send_json(499, {"ok": False, "error": "请求已取消"})
                            return
                        wav = _wav_bytes(b"".join(parts), runner.sample_rate)
                        self.send_response(200)
                        self.send_header("Content-Type", "audio/wav")
                        self.send_header("Content-Length", str(len(wav)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        headers_sent = True
                        self.wfile.write(wav)
                        return

                    # Streaming PCM response (HTTP chunked transfer encoding).
                    # Send 200 headers only after the first non-empty chunk succeeds so
                    # pre-audio failures return a clean HTTP 500 JSON response.
                    for pcm in runner.stream_pcm44k(payload, cancel_event):
                        if cancel_event.is_set():
                            break
                        if not pcm:
                            continue
                        if not headers_sent:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("X-Sample-Rate", str(runner.sample_rate))
                            self.send_header("Transfer-Encoding", "chunked")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            headers_sent = True
                        header = f"{len(pcm):X}\r\n".encode("ascii")
                        self.wfile.write(header)
                        self.wfile.write(pcm)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()

                    if headers_sent:
                        if not cancel_event.is_set():
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        else:
                            self.close_connection = True
                    elif cancel_event.is_set():
                        self._send_json(499, {"ok": False, "error": "请求已取消"})
                    else:
                        self._send_json(500, {"ok": False, "error": "Ming-3.0-tts-tiny 未生成任何音频帧"})
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    cancel_event.set()
                    self.close_connection = True
                except Exception as err:
                    code = _error_code(err)
                    print(f"[ming-tiny] synthesis failed: {code}", file=sys.stderr, flush=True)
                    if not headers_sent and not self.wfile.closed:
                        try:
                            self._send_json(500, {"ok": False, "error": code})
                        except Exception:
                            pass
                    else:
                        # Headers already committed: abort without a terminating 0-chunk so
                        # the client observes an incomplete-stream error instead of invalid HTTP.
                        self.close_connection = True
                finally:
                    runner.unregister_cancel(req_id)
                return

            self._early_reply(404, {"ok": False, "error": "not found"})

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ming-3.0-tts-tiny local HTTP streaming server")
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--upstream-dir", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=28096)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--no-compile-flow", action="store_true")
    parser.add_argument("--no-optimize", action="store_true")
    parser.add_argument("--warmup-ref-audio", default="")
    parser.add_argument("--warmup-ref-text", default="")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    instance = token = ""
    startup = {}
    if args.managed:
        startup = json.load(sys.stdin.buffer)
        instance, token = startup.get("instance"), startup.get("token")
        if (args.host != "127.0.0.1" or not isinstance(instance, str) or not instance
                or not isinstance(token, str) or not token or not token.isascii()):
            parser.error("Invalid managed session")
        args.warmup_ref_audio = startup.get("ref_audio", "")
        args.warmup_ref_text = startup.get("ref_text", "")

    runner = MingRunner(
        args.model_dir,
        args.upstream_dir,
        device=args.device,
        compile_flow=not args.no_compile_flow,
        optimize=not args.no_optimize,
        warmup_ref_audio=args.warmup_ref_audio,
        warmup_ref_text=args.warmup_ref_text,
        warmup_speaker_audio=startup.get("speaker_ref_audio", ""),
        warmup_instruction=startup.get("instruction", ""),
        warmup_mode=startup.get("mode", ""),
        warmup_target_language=startup.get("target_language", "Chinese"),
    )
    shutdown_event = threading.Event()
    handler = make_handler(runner, shutdown_event, instance=instance, token=token)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True

    def _loader() -> None:
        try:
            runner.load()
            print(f"[ming-tiny] ready on http://{args.host}:{args.port}", file=sys.stderr, flush=True)
        except Exception as err:
            runner.load_error = _error_code(err)
            print(f"[ming-tiny] load failed: {runner.load_error} stage={runner.stage} "
                  f"elapsed={time.perf_counter() - runner._started:.2f}s", file=sys.stderr, flush=True)

    threading.Thread(target=_loader, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
