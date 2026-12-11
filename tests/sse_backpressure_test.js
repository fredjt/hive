#!/usr/bin/env node
// ---------------------------------------------------------------------------
// S2 (0.24): backpressure driver — zero-dependency (bare node), run from
// tests/test_dashboard.py like the other drivers.
//
// Exercises the slow-client handling in lib/dashboard/sse.js with fake
// res objects (write() reports full/ok; EventEmitter provides 'drain'):
//
//   1. BOUNDED PENDING: a slow client (write→false) fed a burst of stream
//      deltas + state events drops the stream deltas (client gap-detects
//      and resyncs) and coalesces state events to ≤1 queued per class —
//      the pending buffer does NOT grow with the burst.
//   2. HEALTHY CLIENT UNAFFECTED: a second client whose writes report ok
//      receives every event, uncoalesced, undropped.
//   3. DRAIN RESUMES FULL DELIVERY: emitting 'drain' clears the slow flag
//      and flushes the coalesced backlog; subsequent broadcasts go direct.
//   4. NEVER-DRAIN CLIENT IS CLOSED: SSE_SLOW_CAP consecutive full
//      heartbeat writes destroy the client (EventSource reconnects and
//      rehydrates — the 0.21 T2 contract).
//   5. HEARTBEATS KEEP FLOWING to slow clients (they are the liveness
//      probe; the hb line is written even while slow).
//
// Exit code 0 = all green; 1 = any failure. Each check prints ok/FAIL.
// ---------------------------------------------------------------------------
'use strict';
const assert = require('assert');
const { EventEmitter } = require('events');
const path = require('path');
const sse = require(path.join(__dirname, '..', 'lib', 'dashboard', 'sse.js'));

let failures = 0;
function check(name, fn) {
  try { fn(); console.log('ok   - ' + name); }
  catch (e) { failures++; console.error('FAIL - ' + name + '\n  ' + (e && e.message)); }
}

function fakeRes() {
  const r = new EventEmitter();
  r.written = [];
  r.mode = 'ok';            // 'ok' → write returns true; 'full' → false
  r.destroyed = false;
  r.write = function (msg) { r.written.push(msg); return r.mode === 'ok'; };
  r.destroy = function () { r.destroyed = true; };
  return r;
}

check('1. slow client: stream deltas dropped, state coalesced to ≤1/class', () => {
  sse.sseClients.clear();
  const slow = fakeRes(); slow.mode = 'full';
  const healthy = fakeRes();
  sse.sseClients.add(slow); sse.sseClients.add(healthy);
  for (let i = 0; i < 50; i++) {
    sse.broadcastSSE('spawn-stream-event', { i });
    sse.broadcastSSE('ticket-change', { i });
  }
  const st = sse.sseSlowStats();
  // The FIRST stream delta is the write that reports full — in Node
  // semantics that data is still accepted into the (full) buffer, so it
  // is delivered, not dropped. The remaining 49 are dropped; the client's
  // gap detection resyncs from the wire cursor.
  assert.strictEqual(st.drops, 49, 'stream deltas after the slow-mark are dropped');
  assert.strictEqual(st.pending, 1, 'state class coalesced to ONE queued message');
  assert.strictEqual(st.coalesced, 50);
  assert.strictEqual(st.slow, 1);
  assert.strictEqual(slow.written.length, 1,
    'slow client got only the first (full-reporting) write, not the burst');
  assert.strictEqual(healthy.written.length, 100,
    'healthy client received every event, uncoalesced');
});

check('2. drain clears the slow flag and flushes the backlog', () => {
  const clients = Array.from(sse.sseClients);
  const slow = clients[0];
  slow.mode = 'ok';
  slow.emit('drain');
  assert.strictEqual(sse.sseSlowStats().slow, 0, 'slow flag cleared on drain');
  assert.ok(slow.written.length >= 2, 'backlog flushed through the write path');
  sse.broadcastSSE('ticket-change', { after: true });
  const last = slow.written[slow.written.length - 1];
  assert.ok(last.includes('"after":true'), 'subsequent broadcasts go direct after drain');
});

check('3. never-draining client is closed past the heartbeat cap', () => {
  sse.sseClients.clear();
  const stuck = fakeRes(); stuck.mode = 'full';
  sse.sseClients.add(stuck);
  for (let t = 0; t < sse.SSE_SLOW_CAP; t++) sse.sseHeartbeatTick();
  assert.strictEqual(stuck.destroyed, true,
    'client destroyed after ' + sse.SSE_SLOW_CAP + ' full heartbeat writes');
  assert.strictEqual(sse.sseClients.has(stuck), false, 'removed from the client set');
});

check('4. heartbeats keep flowing to slow clients', () => {
  sse.sseClients.clear();
  const slow = fakeRes(); slow.mode = 'full';
  sse.sseClients.add(slow);
  sse.broadcastSSE('ticket-change', { x: 1 });   // marks slow (write→false)
  const before = slow.written.length;
  sse.sseHeartbeatTick();
  assert.ok(slow.written.length > before, 'hb line written even while slow');
  assert.ok(slow.written[slow.written.length - 1].startsWith(': hb'),
    'the late write is the heartbeat probe');
});

if (failures) { console.error(failures + ' check(s) FAILED'); process.exit(1); }
console.log('all backpressure checks passed');
process.exit(0);
