"""Standalone loopback HTTP streaming server for Ming-3.0-tts-tiny (runs in CUDA venv)."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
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
    return np.clip(np.rint(arr * 32768.0), -32768, 32767).astype("<i2").tobytes()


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
    ) -> None:
        self.model_dir = str(Path(model_dir).expanduser().resolve())
        self.upstream_dir = str(Path(upstream_dir).expanduser().resolve())
        self.device = device
        self.compile_flow = bool(compile_flow)
        self.optimize = bool(optimize)
        self.warmup_ref_audio = str(warmup_ref_audio or "").strip()
        self.warmup_ref_text = str(warmup_ref_text or "").strip()
        self.sample_rate = 44_100
        self.ready = False
        self.load_error: str | None = None

        self._gpu_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_request_id: str | None = None

        self._spk_cache: dict[tuple[str, int], Any] = {}
        self._wav_cache: dict[tuple[str, int], Any] = {}
        self._latent_cache: dict[tuple[str, int], tuple[Any, Any]] = {}

        self.tts = None
        self.engine = None
        self.model = None
        self._torch = None

    def load(self) -> None:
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

            try:
                self.tts = load_quantized_ming_tiny(
                    self.model_dir,
                    device=self.device,
                    text_normalization=False,
                    optimize=self.optimize,
                    compile_flow=self.compile_flow,
                )
            except Exception as err:
                if not self.compile_flow:
                    raise
                print(
                    f"[ming-tiny] compile_flow=True failed ({_error_code(err)}); falling back to compile_flow=False",
                    file=sys.stderr,
                    flush=True,
                )
                self.compile_flow = False
                torch.cuda.empty_cache()
                self.tts = load_quantized_ming_tiny(
                    self.model_dir,
                    device=self.device,
                    text_normalization=False,
                    optimize=self.optimize,
                    compile_flow=False,
                )
        else:
            from ming_tiny.api import MingTinyTTS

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
            try:
                self._warmup()
            except Exception as err:
                print(f"[ming-tiny] warmup warning: {_error_code(err)}", file=sys.stderr, flush=True)

        self.ready = True

    def _warmup(self) -> None:
        torch = self._torch
        t0 = time.perf_counter()
        cancel_ev = threading.Event()
        has_ref = bool(self.warmup_ref_audio and Path(self.warmup_ref_audio).is_file())
        payload = {
            "text": "你好。",
            "mode": "hybrid" if (has_ref and self.warmup_ref_text) else "freeform",
            "ref_audio": self.warmup_ref_audio if has_ref else "",
            "ref_text": self.warmup_ref_text if has_ref else "",
            "target_language": "Chinese",
            "instruction": "Speaking instruction: Speak in this style: natural conversational voice.",
            "seed": 1234,
            "cfg_scale": 2.0,
            "flow_steps": 12,
            "sigma": 0.25,
            "temperature": 0.22,
            "max_decode_steps": 16,
            "min_decode_steps": 13,
            "stream_chunk_steps": 6,
        }
        for _ in self.stream_pcm44k(payload, cancel_ev):
            pass
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        print(f"[ming-tiny] warmup finished in {time.perf_counter() - t0:.2f}s", file=sys.stderr, flush=True)

    def _ref_key(self, ref_audio: str) -> tuple[str, int]:
        path = Path(ref_audio).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError("参考音频文件不存在")
        return str(path), path.stat().st_mtime_ns

    def _get_speaker_embedding(self, ref_audio: str):
        key = self._ref_key(ref_audio)
        emb = self._spk_cache.get(key)
        if emb is None:
            emb = self.engine.extract_speaker_embedding(key[0])
            self._spk_cache[key] = emb
        return emb

    def _get_prompt_latent(self, ref_audio: str):
        key = self._ref_key(ref_audio)
        cached = self._latent_cache.get(key)
        if cached is not None:
            return cached
        wav = self._wav_cache.get(key)
        if wav is None:
            wav = self.engine.extract_prompt_waveform(key[0])
            self._wav_cache[key] = wav
        torch = self._torch
        audio_dev = next(self.model.parameters()).device
        waveform_len = torch.tensor([wav.shape[-1]], device=audio_dev, dtype=torch.long)
        # Seed deterministically so cached latent matches reference behavior.
        gen = torch.Generator(device="cpu")
        gen.manual_seed(1234)
        latent, _ = self.model.audio.encode_latent(wav, waveform_len, generator=gen)
        if not torch.isfinite(latent).all():
            raise FloatingPointError("AudioVAE prompt latent contains NaN or Inf")
        # Keep a bounded cache (max 8 references).
        if len(self._latent_cache) >= 8:
            self._latent_cache.clear()
            self._wav_cache.clear()
        self._latent_cache[key] = (latent, latent.shape[1])
        return self._latent_cache[key]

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

            spk_emb = self._get_speaker_embedding(speaker_ref_audio) if use_speaker else None
            prompt_latent = None
            prompt_latent_steps = 0
            prompt_latent_tokens = 0
            prompt_hidden = None

            if use_prompt_latent:
                prompt_latent, prompt_latent_steps = self._get_prompt_latent(ref_audio)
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
            inputs_embeds = model.get_input_embeddings()(input_ids)

            if prompt_hidden is not None:
                prompt_start = input_ids.shape[1] - prompt_latent_tokens
                inputs_embeds[:, prompt_start:, :] = prompt_hidden.to(dtype=inputs_embeds.dtype)

            if speaker_position is not None:
                if spk_emb is None:
                    inputs_embeds[:, speaker_position, :].zero_()
                else:
                    se = spk_emb.to(device=device, dtype=dtype)
                    if se.ndim == 1:
                        se = se.unsqueeze(0)
                    inputs_embeds[:, speaker_position, :] = model.spk_head(se)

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
            generated: list[Any] = []
            pending_stream: list[Any] = []
            vae_kv = None
            vae_state = (None, None, None)

            if is_base_protocol:
                attention_mask = torch.ones(input_ids.shape, device=device)
                position_ids = (attention_mask.cumsum(-1) - 1).masked_fill_(attention_mask == 0, 1)

            with autocast_ctx():
                current_embeds = inputs_embeds
                decode_iterations = max_decode_steps if old_shift_decode else max_decode_steps + 1

                for _ in range(decode_iterations):
                    if cancel_event.is_set():
                        return
                    current_length = current_embeds.shape[1]
                    if is_base_protocol:
                        outputs = model.model(
                            attention_mask=attention_mask,
                            position_ids=position_ids,
                            inputs_embeds=current_embeds,
                            past_key_values=past_key_values,
                            use_cache=True,
                            output_hidden_states=True,
                            return_dict=True,
                        )
                    else:
                        cache_position = torch.arange(
                            offset, offset + current_length, device=device, dtype=torch.long
                        )
                        position_ids = cache_position.unsqueeze(0)
                        outputs = model.model(
                            inputs_embeds=current_embeds,
                            position_ids=position_ids,
                            cache_position=cache_position,
                            past_key_values=past_key_values,
                            use_cache=True,
                            output_hidden_states=True,
                            return_dict=True,
                        )
                    hidden = outputs.hidden_states[-1][:, -1:, :]
                    generated_steps = len(generated)
                    stop_p = 0.0
                    if not old_shift_decode:
                        stop_p = model.stop_head(hidden).softmax(dim=-1)[0, 0, 1].float().item()
                        if generated_steps >= min_decode_steps and stop_p > stop_threshold:
                            break
                    if generated_steps >= max_decode_steps:
                        break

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
                    generated.append(sampled)
                    pending_stream.append(sampled)

                    past_key_values = outputs.past_key_values
                    offset += current_length
                    current_embeds = model.linear_proj_audio(sampled)
                    if history_size == patch_size:
                        latent_history.copy_(sampled)
                    else:
                        latent_history[:, :-patch_size, :] = latent_history[:, patch_size:, :].clone()
                        latent_history[:, -patch_size:, :] = sampled

                    generated_steps = len(generated)
                    if is_base_protocol:
                        position_ids = (position_ids[0][-1] + 1).view(1, -1)
                        attention_mask = torch.ones(current_embeds.shape[0], 1, device=current_embeds.device)

                    should_stop = False
                    if old_shift_decode:
                        stop_p = model.stop_head(hidden).softmax(dim=-1)[0, 0, 1].float().item()
                        if generated_steps >= min_decode_steps and stop_p > stop_threshold:
                            should_stop = True

                    if should_stop:
                        break

                    # Keep at least 1 step buffered until generation finishes so the final
                    # chunk always invokes decode(..., last_chunk=True) to flush ISTFT tail.
                    if stream_chunk_steps > 0 and len(pending_stream) > stream_chunk_steps:
                        chunk_latents = torch.cat(pending_stream[:stream_chunk_steps], dim=1)
                        pending_stream = pending_stream[stream_chunk_steps:]
                        wav_np, vae_state, vae_kv = self._decode_vae_chunk(
                            chunk_latents, kv=vae_kv, state=vae_state, last_chunk=False, autocast_ctx=autocast_ctx
                        )
                        if cancel_event.is_set():
                            return
                        pcm = _pcm16_bytes(wav_np)
                        if pcm:
                            yield pcm

            if cancel_event.is_set():
                return
            if not generated:
                raise RuntimeError("Ming-3.0-tts-tiny 未生成任何音频帧")

            if stream_chunk_steps > 0:
                if pending_stream:
                    tail_latents = torch.cat(pending_stream, dim=1)
                    wav_np, vae_state, vae_kv = self._decode_vae_chunk(
                        tail_latents, kv=vae_kv, state=vae_state, last_chunk=True, autocast_ctx=autocast_ctx
                    )
                    pcm = _pcm16_bytes(wav_np)
                    if pcm:
                        yield pcm
            else:
                all_latents = torch.cat(generated, dim=1)
                with autocast_ctx():
                    wav_t = model.audio.infer_from_latent(all_latents).float()
                pcm = _pcm16_bytes(wav_t.detach().cpu().squeeze().numpy())
                if pcm:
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
                if runner.load_error:
                    self._send_json(500, {"ok": False, "ready": False, "error": runner.load_error})
                else:
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "ready": runner.ready,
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
            print(f"[ming-tiny] load failed: {runner.load_error}", file=sys.stderr, flush=True)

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
