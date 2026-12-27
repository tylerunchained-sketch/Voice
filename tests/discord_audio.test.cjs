"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { Playback, mono16k, codec, FRAME_BYTES } = require("../voice/bridge/audio.cjs");

const { Clock } = require("./discord_helpers.cjs");

function sink() {
  const packets = [], events = [], states = [], clock = new Clock();
  const conn = {
    playOpusPacket(buffer) { packets.push([clock.time, buffer[0]]); return true; },
    setSpeaking(speaking) { states.push(speaking); },
  };
  let allocated = 0;
  const playback = new Playback({
    emit: (event) => events.push(event), connection: () => conn, clock,
    makeCodec() {
      allocated++;
      return {
        encode(data, samples) {
          assert.equal(data.length, FRAME_BYTES);
          assert.equal(samples, 960);
          return data.subarray(0, 1);
        },
        delete() { allocated--; },
      };
    },
  });
  const send = (type, gen, bytes) => playback.receive({
    type, gen, pcm: bytes && Buffer.alloc(bytes, gen).toString("base64"),
  });
  return { playback, send, packets, clock, events, conn, states, allocated: () => allocated };
}

test("real 48 kHz stereo Opus round trip yields 20 ms of 16 kHz mono and both channels contribute", () => {
  const data = Buffer.alloc(FRAME_BYTES);
  for (let frame = 0; frame < 960; frame++) {
    data.writeInt16LE(Math.round(Math.sin(frame * Math.PI / 48) * 16000), frame * 4);
    data.writeInt16LE(Math.round(Math.sin(frame * Math.PI / 48) * 8000), frame * 4 + 2);
  }
  const encoder = codec(), decoder = codec();
  try {
    const packet = encoder.encode(data, 960);
    assert.ok(packet.length > 0 && packet.length < FRAME_BYTES);
    const out = mono16k(decoder.decode(packet));
    assert.equal(out.length, 640);
    const samples = Array.from({ length: 320 }, (_, i) => out.readInt16LE(i * 2));
    assert.ok(Math.max(...samples) > 6000 && Math.min(...samples) < -6000);
    assert.equal(mono16k(Buffer.from([0, 0, 6, 0, 0, 0, 6, 0, 0, 0, 6, 0])).readInt16LE(), 3);
    assert.throws(() => mono16k(Buffer.alloc(3)));
  } finally {
    encoder.delete();
    decoder.delete();
  }
});

test("short first burst bridges a late second chunk without silence or cursor drift", () => {
  const s = sink();
  s.send("pcm", 1, FRAME_BYTES * 4);
  s.clock.advance(125);
  s.send("pcm", 1, FRAME_BYTES * 8);
  s.send("end", 1);
  s.clock.advance(400);
  assert.deepEqual(s.packets.slice(0, 12), Array.from({ length: 12 }, (_, i) => [60 + 20 * i, 1]));
  assert.equal(s.events[0].started, true);
  assert.equal(s.events[0].ms, 20);
  assert.equal(s.events[1].ms, 80);
  assert.equal(s.events.at(-1).ms, 240);
  assert.equal(s.packets.length, 17);
});

test("a 16-sample filter lookahead does not force a silence packet at the refill boundary", () => {
  const s = sink();
  const held = 16 * 2 * 4;
  s.send("pcm", 1, FRAME_BYTES * 4 - held);
  s.clock.advance(125);
  s.send("pcm", 1, FRAME_BYTES * 8);
  s.send("pcm", 1, held);
  s.send("end", 1);
  s.clock.advance(400);
  assert.deepEqual(s.packets.slice(0, 12).map(([t]) => t), [60, 80, 100, 128, 140, 160, 180, 200, 220, 240, 260, 280]);
  assert.ok(s.packets.slice(0, 12).every(([, v]) => v === 1));
  assert.equal(s.events.at(-1).ms, 240);
});

test("full and finished bursts wake immediately even between clock ticks", () => {
  for (const [frames, end] of [[5, false], [1, true]]) {
    const s = sink();
    s.send("pcm", 1, FRAME_BYTES * frames);
    if (end) s.send("end", 1);
    s.clock.advance(0);
    assert.deepEqual(s.packets, [[0, 1]]);
  }
  const s = sink();
  s.send("pcm", 1, FRAME_BYTES);
  s.clock.advance(12);
  s.send("pcm", 1, FRAME_BYTES * 4);
  s.clock.advance(8);
  assert.deepEqual(s.packets, [[12, 1]]);
});

test("rebuffer only after starvation and cancel a priming generation without leaking sound", () => {
  const s = sink();
  s.send("pcm", 1, FRAME_BYTES * 5);
  s.clock.advance(110);
  s.send("pcm", 1, FRAME_BYTES);
  s.clock.advance(65);
  assert.deepEqual(s.packets.filter(([, v]) => v === 1).map(([t]) => t), [0, 20, 40, 60, 80]);
  s.clock.advance(5);
  assert.deepEqual(s.packets.at(-1), [180, 1]);
  s.send("pcm", 2, FRAME_BYTES * 2);
  s.clock.advance(25);
  s.send("stop", 2);
  s.clock.advance(200);
  assert.ok(!s.packets.some(([, v]) => v === 2));
  assert.equal(s.clock.jobs.size, 0);
  assert.equal(s.allocated(), 0);
});

test("slow supply can bridge a late refill, but never hold a short clip indefinitely", () => {
  for (const bufferMs of [100, 480]) {
    const s = sink();
    s.playback.receive({ type: "pcm", gen: 1, bufferMs, pcm: Buffer.alloc(5 * FRAME_BYTES, 1).toString("base64") });
    s.clock.advance(175);
    s.send("pcm", 1, FRAME_BYTES * 10);
    s.send("end", 1);
    s.clock.advance(600);
    assert.equal(s.events.filter(e => e.started).length, 1);
    assert.equal(s.events.filter(e => e.underruns === 1 && e.gapMs === undefined).length, bufferMs === 100 ? 1 : 0);
    assert.equal(s.packets.filter(([, v]) => v === 1).length, 15);
    assert.equal(s.packets[0][0], bufferMs === 100 ? 0 : 175);
  }
  const s = sink();
  s.playback.receive({ type: "pcm", gen: 1, bufferMs: 10000, pcm: Buffer.alloc(FRAME_BYTES, 1).toString("base64") });
  s.clock.advance(240);
  assert.deepEqual(s.packets, [[240, 1]]);
});

test("a starvation episode spans padding and rebuffering, excluding intentional pauses", () => {
  const s = sink();
  s.send("pcm", 1, 5 * FRAME_BYTES);
  s.clock.advance(200);
  s.send("pause", 1);
  s.clock.advance(600);
  s.send("resume", 1);
  s.clock.advance(100);
  s.send("pcm", 1, 5 * FRAME_BYTES);
  s.send("end", 1);
  s.clock.advance(300);
  assert.deepEqual(s.events.filter(e => e.gapMs !== undefined).map(e => e.gapMs), [220]);
  assert.equal(s.events.at(-1).ms, 200);
  assert.equal(s.events.filter(e => e.started).length, 1);
});

test("split PCM, final partial packet, five silence frames and dispatch-only cursor", () => {
  const s = sink();
  s.send("pcm", 1, 173);
  s.clock.advance(40);
  assert.equal(s.packets.length, 0);
  s.send("pcm", 1, FRAME_BYTES * 14 + 192 - 173);
  s.send("end", 1);
  s.clock.advance(600);
  const voiced = s.packets.filter(([, v]) => v === 1);
  assert.equal(voiced.length, 15);
  assert.deepEqual(voiced.slice(0, 3), [[40, 1], [60, 1], [80, 1]]);
  assert.deepEqual(s.packets.slice(-5).map(([, v]) => v), [248, 248, 248, 248, 248]);
  assert.deepEqual(s.events.filter(e => e.type === "cursor").map(e => e.ms), [20, 100, 220, 281]);
  assert.deepEqual(s.events.at(-1), { type: "drained", gen: 1, ms: 281, failed: false, uncertain: false });
  assert.equal(s.states.at(-1), false);
  assert.equal(s.allocated(), 0);
  assert.equal(s.clock.jobs.size, 0);
});

test("pause freezes the cursor, stop retires all old controls and a new turn takes over immediately", () => {
  const s = sink();
  s.send("pause", 1);
  s.send("pcm", 1, FRAME_BYTES * 25);
  s.clock.advance(160);
  assert.equal(s.packets.length, 0);
  s.send("resume", 1);
  s.clock.advance(40);
  assert.deepEqual(s.packets.map(([t]) => t), [160, 180, 200]);
  s.send("pause", 1);
  s.clock.advance(260);
  assert.equal(s.events.at(-1).ms, 60);
  assert.equal(s.playback.canHear(false), false);
  assert.equal(s.playback.canHear(true), true);
  s.send("stop", 1);
  const boundary = s.packets.length;
  s.send("pcm", 2, FRAME_BYTES * 3);
  for (const type of ["stop", "pause", "resume", "pcm", "end"]) s.send(type, 1, FRAME_BYTES);
  s.send("end", 2);
  s.clock.advance(200);
  assert.deepEqual(s.packets.slice(boundary).map(([, v]) => v), [2, 2, 2, 248, 248, 248, 248, 248]);
  assert.deepEqual(s.events.filter(e => e.type === "drained").map(e => [e.gen, e.ms]), [[2, 60]]);
  assert.equal(s.playback.canHear(false), false);
  s.clock.advance(400);
  assert.equal(s.playback.canHear(false), true);
  s.send("resume", 2);
  s.send("pcm", 2, FRAME_BYTES);
  assert.equal(s.allocated(), 0);
  assert.equal(s.clock.jobs.size, 0);
});

test("stop before first chunk and overriding an unfinished generation cannot resurrect stale timers", () => {
  const s = sink();
  s.send("stop", 1);
  s.send("pcm", 1, FRAME_BYTES);
  s.send("pcm", 2, FRAME_BYTES * 2);
  const delayed = [...s.clock.jobs][0].callback;
  s.send("pcm", 3, FRAME_BYTES * 30);
  delayed();
  s.clock.advance(40);
  s.send("stop", 3);
  s.clock.advance(150);
  assert.deepEqual(s.packets.map(([, v]) => v), [3, 3, 3, 248, 248, 248, 248, 248]);
  assert.equal(s.states.at(-1), false);
  assert.equal(s.clock.jobs.size, 0);
  assert.equal(s.allocated(), 0);
});

test("malformed payload and broken transport fail once and free codecs, then the next generation works", () => {
  const s = sink();
  s.playback.receive({ type: "pcm", gen: 1, pcm: "invalid!" });
  s.send("pcm", 2, 3);
  s.send("end", 2);
  const play = s.conn.playOpusPacket;
  s.conn.playOpusPacket = () => false;
  s.send("pcm", 3, FRAME_BYTES);
  s.clock.advance(80);
  s.conn.playOpusPacket = () => { throw new Error("private"); };
  s.send("pcm", 4, FRAME_BYTES);
  s.clock.advance(80);
  s.conn.playOpusPacket = play;
  s.send("pcm", 5, FRAME_BYTES);
  s.send("end", 5);
  s.clock.advance(200);
  assert.deepEqual(s.events.filter(e => e.type === "drained").map(e => [e.gen, e.failed, e.uncertain]),
    [[1, true, true], [2, true, true], [3, true, true], [4, true, true], [5, false, false]]);
  assert.equal(s.clock.jobs.size, 0);
  assert.equal(s.allocated(), 0);
});
