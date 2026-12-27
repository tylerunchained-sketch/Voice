"use strict";

// One 20 ms stereo packet at 48 kHz. The final packet can contain padding.
const FRAME_BYTES = 960 * 4;
const READY_FRAMES = 5;
const MAX_WAIT_TICKS = 3;
const REFILL_GRACE_MS = 8;
const SILENCE = Buffer.from([0xf8, 0xff, 0xfe]);
const CLOCK = {
  now: () => performance.now(),
  after: (ms, callback) => setTimeout(callback, ms),
  cancel: (timer) => clearTimeout(timer),
};

function codec() {
  const Opus = require("opusscript");
  return new Opus(48000, 2, Opus.Application.AUDIO);
}

// The input side of the original bridge averages both channels and three
// consecutive samples. Opus always produces a multiple of three stereo frames.
function mono16k(pcm) {
  if (!Buffer.isBuffer(pcm) || pcm.length % 12) throw new Error("Invalid decoded PCM");
  const out = Buffer.allocUnsafe(pcm.length / 6);
  for (let offset = 0; offset < pcm.length; offset += 12) {
    let sum = 0;
    for (let i = 0; i < 12; i += 2) sum += pcm.readInt16LE(offset + i);
    out.writeInt16LE(Math.round(sum / 6), offset / 6);
  }
  return out;
}

// VoiceConnection.playOpusPacket dispatches immediately. This gives us the
// original dispatch clock without patching SDK internals or maintaining a
// separate decoder cursor. Never count silence, buffering or cancelled packets.
class Playback {
  constructor({ emit, connection, clock = CLOCK, makeCodec = codec }) {
    this.emit = emit;
    this.connection = connection;
    this.clock = clock;
    this.makeCodec = makeCodec;
    this.retired = -1;
    this.active = null;
    this.quietSince = -Infinity;
    this.silence = null;
  }

  canHear(barge) {
    return barge || (!this.active && this.clock.now() - this.quietSince >= 400);
  }

  // After a stop, transmit only the five Opus silence frames required at
  // a discontinuity. A new reply can take over this clock immediately.
  hush(left) {
    this.cancelSilence();
    const conn = this.connection();
    if (!conn) return;
    const job = this.silence = { left };
    const tick = () => {
      if (this.silence !== job || this.connection() !== conn) return;
      try {
        if (job.left > 0 && conn.playOpusPacket(SILENCE)) {
          job.left--;
          job.timer = this.clock.after(20, tick);
          return;
        }
        conn.setSpeaking(false);
      } catch {
        // The connection can close between the last packet and the padding.
      }
      if (this.silence === job) this.silence = null;
    };
    tick();
  }

  cancelSilence() {
    if (this.silence) this.clock.cancel(this.silence.timer);
    this.silence = null;
  }

  report(stream, type = "cursor", failed = false, timing = {}) {
    this.emit({ type, gen: stream.gen, ms: stream.frames / 48, uncertain: failed, failed, ...timing });
  }

  retire({ failed = false, notify = false, silence = false } = {}) {
    const stream = this.active;
    if (!stream) return;
    this.active = null;
    this.retired = Math.max(this.retired, stream.gen);
    this.quietSince = this.clock.now();
    this.clock.cancel(stream.timer);
    stream.encoder?.delete();
    if (notify) this.report(stream, "drained", failed);
    if (silence && stream.padding) this.hush(stream.padding);
    else {
      try { this.connection()?.setSpeaking(false); } catch { /* connection closed */ }
    }
  }

  disconnect() {
    this.cancelSilence();
    this.retire({ failed: true, notify: true });
  }

  interrupt() {
    if (this.active) this.report(this.active);
    this.retire({ silence: true });
  }

  receive(event) {
    const { gen, type } = event;
    if (!Number.isSafeInteger(gen) || gen < 0) throw new Error("Invalid generation");
    if (gen <= this.retired || gen < this.active?.gen) return;
    if (type === "stop") {
      this.retire({ silence: true });
      this.retired = gen;
      return;
    }
    if (this.active?.gen !== gen) {
      this.cancelSilence();
      this.retire();
      const now = this.clock.now();
      this.active = {
        gen, frames: 0, audio: [], tail: Buffer.alloc(0), paused: false, ended: false,
        next: now, lastReport: now, padding: 0, primed: false, waited: 0,
        target: READY_FRAMES, starvation: null, underruns: 0, held: 0,
      };
    }
    const stream = this.active;
    try {
      if (!this.connection()) throw new Error("Disconnected");
      if (type === "pause" || type === "resume") {
        if (!stream.paused && type === "pause") stream.held = this.clock.now();
        if (stream.paused && type === "resume" && stream.starvation !== null) {
          stream.starvation += this.clock.now() - stream.held;
        }
        stream.paused = type === "pause";
      } else if (type === "pcm") {
        if (stream.ended || typeof event.pcm !== "string") throw new Error("Unexpected audio");
        const data = Buffer.from(event.pcm, "base64");
        if (!data.length || data.toString("base64") !== event.pcm) throw new Error("Invalid base64");
        const joined = stream.tail.length ? Buffer.concat([stream.tail, data]) : data;
        let i = 0;
        for (; i + FRAME_BYTES <= joined.length; i += FRAME_BYTES) {
          stream.audio.push(joined.subarray(i, i + FRAME_BYTES));
        }
        stream.tail = joined.subarray(i);
        if (Number.isFinite(event.bufferMs)) {
          stream.target = Math.max(READY_FRAMES, Math.min(24, Math.ceil(event.bufferMs / 20)));
        }
      } else if (type === "end") {
        if (stream.ended) return;
        if (stream.tail.length % 4) throw new Error("Misaligned PCM");
        if (stream.tail.length) stream.audio.push(stream.tail);
        stream.tail = Buffer.alloc(0);
        stream.ended = true;
      } else {
        throw new Error("Unknown playback action");
      }
      // Before the first packet there is no dispatch cadence to preserve.
      // Wake as soon as the buffer fills or the entire short clip arrives.
      if (stream.timer && !stream.frames && !stream.paused && stream.audio.length &&
          (stream.ended || stream.audio.length >= stream.target) && stream.next > this.clock.now()) {
        this.clock.cancel(stream.timer);
        stream.timer = null;
        stream.next = this.clock.now();
      }
      if (!stream.timer) this.schedule(stream);
    } catch {
      this.retire({ failed: true, notify: true, silence: true });
    }
  }

  schedule(stream, retry = false) {
    const due = stream.next + (retry ? REFILL_GRACE_MS : 0);
    const delay = Math.max(0, due - this.clock.now());
    stream.timer = this.clock.after(delay, () => {
      if (this.active !== stream) return;
      try {
        this.tick(stream, retry);
      } catch {
        this.retire({ failed: true, notify: true });
      }
    });
  }

  tick(stream, retry) {
    const conn = this.connection();
    if (!conn) throw new Error("Disconnected");
    // The resampler can leave a packet just short. Give a late refill one
    // chance before committing to 20 ms of silence. Keep the original clock.
    if (!retry && stream.primed && !stream.paused && !stream.ended && !stream.audio.length &&
        this.clock.now() < stream.next + REFILL_GRACE_MS) {
      return this.schedule(stream, true);
    }
    // Count starvation once per empty run, excluding holds and final padding.
    if (stream.primed && !stream.paused && !stream.ended && !stream.audio.length) {
      stream.primed = false;
      stream.waited = 0;
      stream.starvation = stream.next;
      this.report(stream, "cursor", false, { underruns: ++stream.underruns });
    }
    // Bound startup even if the whole first clause is shorter than the reserve.
    if (!stream.paused && !stream.primed && stream.audio.length) {
      const limit = Math.max(MAX_WAIT_TICKS, Math.ceil(stream.target / 2));
      stream.primed = stream.ended || stream.audio.length >= stream.target || stream.waited >= limit;
      if (!stream.primed) stream.waited++;
    }
    if (!stream.paused && stream.primed && stream.audio.length) {
      const data = stream.audio.shift();
      let frame = data;
      if (data.length !== FRAME_BYTES) {
        frame = Buffer.alloc(FRAME_BYTES);
        data.copy(frame);
      }
      stream.encoder ??= this.makeCodec();
      const packet = stream.encoder.encode(frame, 960);
      if (!conn.playOpusPacket(packet)) throw new Error("Audio dispatch failed");
      stream.frames += data.length / 4;
      stream.padding = 5;
      if (stream.frames === data.length / 4) {
        this.report(stream, "cursor", false, { started: true, underruns: 0 });
      } else if (stream.starvation !== null) {
        const gapMs = Math.max(0, Math.round(this.clock.now() - stream.starvation));
        this.report(stream, "cursor", false, { gapMs, underruns: stream.underruns });
        stream.starvation = null;
      }
    } else if (stream.padding > 0) {
      if (!conn.playOpusPacket(SILENCE)) throw new Error("Silence dispatch failed");
      stream.padding--;
      if (!stream.padding) conn.setSpeaking(false);
    } else if (stream.ended && !stream.audio.length) {
      this.retire({ notify: true });
      return;
    }
    const now = this.clock.now();
    if (now - stream.lastReport >= 120) {
      this.report(stream);
      stream.lastReport = now;
    }
    // Correct modest JS timer drift, but never burst through a backlog after a stall.
    stream.next = Math.max(stream.next + 20, now + 10);
    this.schedule(stream);
  }
}

module.exports = { Playback, mono16k, codec, CLOCK, FRAME_BYTES };
