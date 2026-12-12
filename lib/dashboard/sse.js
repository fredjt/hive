// SSE file-watcher: watches the live .company tree and pushes
// change events to every connected browser tab (G8: split out
// of server.js).
const fs = require('fs');
const path = require('path');

const sseClients = new Set();
let fileWatchers = [];

// T2 (0.22): the stream event rides the SSE channel — push, not
// nudge-plus-refetch. The per-spawn push cursor is the lines ALREADY
// PUSHED for each stream file (the delta is read from here, so nothing
// is ever resent); the global cursor is the per-spawn line index the
// server-side merge has pushed. Both are PROCESS state: a server
// restart resets them, and the client's wire catch-up (the demoted
// cursor fetch on open / SSE reconnect) is the source of truth — the
// client dedupes on (from, next) per spawn and on (spawn_id, line)
// globally, so a stale push is ignored, never duplicated.
const streamPushCursor = {};  // spawn_id -> lines already pushed
let globalPushCursor = {};    // spawn_id -> lines the merge has pushed

// ---------------------------------------------------------------------------
// S1 (0.24): bounded reads — the shared incremental stream reader.
//
// Before: every watcher event and every stream poll re-read the ENTIRE
// stream file (readFileSync + split) — O(file) per read on files that
// only ever grow (logs/streams/*.jsonl are never rotated). After: a
// per-file cache { ino, size, offset, lines, head } makes the common
// case O(delta):
//
//   - cache hit (same inode, size >= cached size, head fingerprint
//     matches) → read ONLY the bytes [offset, size) and append the
//     complete lines they contain;
//   - a trailing PARTIAL line (no '\n' yet) is held back until its
//     newline lands — which also retires the latent duplicate
//     parse_error push a mid-write append can cause today (the partial
//     is served once, then the cursor skips the completed line);
//   - size < cached size (log-rotate's in-place truncate: same inode,
//     smaller), a different inode (file replaced), or a changed head
//     fingerprint (truncated AND regrown past the old size between
//     reads) → full re-read, cache reset. Correctness never depends on
//     the cache — every reset path is a plain whole-file read;
//   - LRU-bounded by total cached bytes (64 MB); evicting an entry
//     just means its next read is full. A single file larger than the
//     cap is never evictable — it stays cached (memory ≈ one whole-file
//     read, the same peak the old code hit on every read).
//
// Line semantics match the old whole-file reader EXACTLY for any file
// whose lines are newline-terminated (the only shape the harness and
// every writer in the tree produce): split('\n'), drop empties. The
// `lines` array is SHARED between readers — treat it as read-only.
// ---------------------------------------------------------------------------
const STREAM_CACHE_MAX_BYTES = 64 * 1024 * 1024;
const STREAM_CACHE_HEAD_BYTES = 64;   // fingerprint: first bytes of the file
const streamCache = new Map();        // file -> { ino, size, offset, lines, head, bytes }
let bytesReadTotal = 0;               // cumulative bytes read (test hook)

function readStats() {
  let cachedBytes = 0;
  for (const e of streamCache.values()) cachedBytes += e.bytes;
  return { bytesRead: bytesReadTotal, cacheFiles: streamCache.size, cachedBytes };
}

function resetReadStats() {
  bytesReadTotal = 0;
  streamCache.clear();
}

function readFileHead(file, n) {
  const fd = fs.openSync(file, 'r');
  try {
    const b = Buffer.alloc(n);
    const got = fs.readSync(fd, b, 0, n, 0);
    bytesReadTotal += got > 0 ? got : 0;
    return got > 0 ? b.slice(0, got) : Buffer.alloc(0);
  } catch { return null; } finally { try { fs.closeSync(fd); } catch {} }
}

// The shared reader. Returns { lines, total } or null when the file is
// missing/unreadable (callers keep their existing not-found envelopes).
function readStreamLinesBounded(file) {
  let st;
  try { st = fs.statSync(file); } catch { return null; }
  if (!st.isFile()) return null;
  let e = streamCache.get(file);
  if (e) {
    // Invalidate: replaced (inode), truncated in place (smaller), or
    // rewritten under us (head fingerprint — catches truncate+regrow
    // past the old size, which the size check alone cannot see).
    if (e.ino !== st.ino || st.size < e.size) {
      streamCache.delete(file); e = undefined;
    } else {
      const head = readFileHead(file, STREAM_CACHE_HEAD_BYTES);
      if (!head || !head.equals(e.head)) {
        streamCache.delete(file); e = undefined;
      }
    }
  }
  if (!e) {
    let text;
    try { text = fs.readFileSync(file, 'utf8'); } catch { return null; }
    bytesReadTotal += st.size;
    // Split at the last '\n': everything before it is complete-line
    // territory; everything after is a PARTIAL line — held back in
    // `partial` until its newline lands (never served, never consumed).
    const idx = text.lastIndexOf('\n');
    const lines = [];
    if (idx !== -1) {
      const parts = text.slice(0, idx + 1).split('\n');
      parts.pop();                              // '' after the trailing '\n'
      for (const p of parts) if (p) lines.push(p);
    }
    e = { ino: st.ino, size: st.size, offset: st.size, lines,
          partial: idx === -1 ? text : text.slice(idx + 1),
          // Fingerprint = first 64 BYTES of the file (byte-exact even
          // when the prefix holds multi-byte characters).
          head: Buffer.from(text.slice(0, STREAM_CACHE_HEAD_BYTES), 'utf8').slice(0, STREAM_CACHE_HEAD_BYTES),
          bytes: Buffer.byteLength(text) };
  } else if (st.size > e.offset) {
    // Delta read: only the bytes appended since the last read.
    const fd = fs.openSync(file, 'r');
    let text;
    let got = 0;
    try {
      const len = st.size - e.offset;
      const buf = Buffer.alloc(len);
      while (got < len) {
        const n = fs.readSync(fd, buf, got, len - got, e.offset + got);
        if (n <= 0) break;
        got += n;
      }
      bytesReadTotal += got;
      text = buf.slice(0, got).toString('utf8');
    } finally { try { fs.closeSync(fd); } catch {} }
    // The held-back partial prefixes the delta, so a line completed
    // across two appends is served exactly once, whole.
    const combined = e.partial + text;
    const idx = combined.lastIndexOf('\n');
    if (idx === -1) {
      e.partial = combined;
    } else {
      const parts = combined.slice(0, idx + 1).split('\n');
      parts.pop();
      for (const p of parts) if (p) e.lines.push(p);
      e.partial = combined.slice(idx + 1);
    }
    e.offset += got;
    e.size = Math.max(e.size, e.offset);
    e.bytes += Buffer.byteLength(text);
  }
  // LRU: refresh recency (delete+set moves to the back), then evict
  // oldest-first while over the byte cap. The file just read is kept.
  streamCache.delete(file);
  streamCache.set(file, e);
  let total = 0;
  for (const [k, v] of streamCache) {
    total += v.bytes;
    if (total > STREAM_CACHE_MAX_BYTES && k !== file) {
      streamCache.delete(k);
      total -= v.bytes;
    }
  }
  return { lines: e.lines, total: e.lines.length };
}

// ---------------------------------------------------------------------------
// S1 (0.24): windowed tail for /api/logs/<file>. Before: readFileSync of
// the WHOLE log (daemon logs rotate at 50 MB) per panel refresh. After:
// read the last min(size, 512 KB) bytes, split, take the last 200 parts
// — the response is IDENTICAL to the old whole-file computation for any
// input:
//
//   - window covers the whole file → the split IS the whole-file split;
//   - window starts mid-line → its first part is a fragment; with
//     >= maxLines+1 parts the last maxLines are exactly the whole-file
//     tail regardless. Fewer parts → double the window and retry (long-
//     line files converge to a whole-file read — the old cost, no more).
//   - totalLines = newline count + 1 (exactly split('\n').length: '\n'
//     never occurs inside a multi-byte UTF-8 sequence), counted in 64 KB
//     chunks and memoized on (inode, size) — an unchanged file costs one
//     stat; a grown file re-counts in chunks (no whole-file string is
//     ever materialized for the count).
// ---------------------------------------------------------------------------
const LOG_TAIL_WINDOW = 512 * 1024;
const logTailMemo = new Map();   // file -> { ino, size, totalLines }

// S4 (0.24): a file ending in '\n' splits with a trailing empty part —
// that empty string is NOT a line. Dropping it keeps the window at the
// real last maxLines lines (the pre-0.24 slice included the phantom,
// showing 199 real lines under a "last 200" header).
function dropPhantomLine(parts) {
  if (parts.length && parts[parts.length - 1] === '') parts.pop();
  return parts;
}

function readLogTail(file, maxLines) {
  maxLines = maxLines || 200;
  let st;
  try { st = fs.statSync(file); } catch { return null; }
  if (!st.isFile()) return null;
  let m = logTailMemo.get(file);
  if (!m || m.ino !== st.ino || m.size !== st.size) {
    let nl = 0;
    let lastByte = -1;
    const CH = 64 * 1024;
    const fd = fs.openSync(file, 'r');
    try {
      const buf = Buffer.alloc(CH);
      let pos = 0;
      while (pos < st.size) {
        const n = fs.readSync(fd, buf, 0, Math.min(CH, st.size - pos), pos);
        if (n <= 0) break;
        for (let i = 0; i < n; i++) if (buf[i] === 0x0A) nl++;
        lastByte = buf[n - 1];
        bytesReadTotal += n;
        pos += n;
      }
    } finally { try { fs.closeSync(fd); } catch {} }
    // S4 (0.24): the total counts REAL lines — a trailing newline
    // terminates the last line instead of adding a phantom empty one
    // (the pre-0.24 split('\n') count called a 250-line log 251).
    m = { ino: st.ino, size: st.size,
          totalLines: nl + ((lastByte !== -1 && lastByte !== 0x0A) ? 1 : 0) };
    logTailMemo.set(file, m);
  }
  let win = Math.min(st.size, LOG_TAIL_WINDOW);
  for (;;) {
    const start = st.size - win;
    let parts;
    if (start === 0) {
      let text;
      try { text = fs.readFileSync(file, 'utf8'); } catch { return null; }
      bytesReadTotal += st.size;
      parts = dropPhantomLine(text.split('\n'));
    } else {
      const fd = fs.openSync(file, 'r');
      let buf;
      try {
        buf = Buffer.alloc(win);
        let got = 0;
        while (got < win) {
          const n = fs.readSync(fd, buf, got, win - got, start + got);
          if (n <= 0) break;
          got += n;
        }
        bytesReadTotal += got;
        parts = dropPhantomLine(buf.slice(0, got).toString('utf8').split('\n'));
      } finally { try { fs.closeSync(fd); } catch {} }
    }
    // Whole file in window → exact by construction. Mid-line window
    // start → the first part is a fragment; with >= maxLines+1 parts the
    // last maxLines are the whole-file tail regardless.
    if (start === 0 || parts.length >= maxLines + 1) {
      return { content: parts.slice(-maxLines).join('\n'), totalLines: m.totalLines };
    }
    if (win >= st.size) break;
    win = Math.min(st.size, win * 2);
  }
  return null;   // unreachable — the whole-file branch always terminates
}

function parseStreamLine(line) {
  try { return JSON.parse(line); }
  catch { return { type: 'parse_error', raw: String(line).slice(0, 500) }; }
}

// ── S2 (0.24): backpressure-aware broadcast ────────────────────────────────
// res.write() returning false means the client's socket buffer is full — one
// stalled tab must not grow the server's memory without bound. Per-client
// state rides on the res object itself (no side map to leak; GC owns it):
//   slow          — last write reported full; cleared when 'drain' fires
//   pending       — coalesced STATE-class events: at most ONE queued message
//                   per event class (latest wins), flushed on drain
//   drops         — stream-class deltas skipped while slow. Safe by design:
//                   the deltas carry wire cursors (from/next/line), so the
//                   client's gap detection turns a drop into a catch-up fetch
//                   (S1 made that fetch cheap).
//   stalledWrites — consecutive heartbeat writes that reported full; past
//                   SSE_SLOW_CAP the client is destroyed — EventSource
//                   reconnects and rehydrates (the 0.21 T2 contract).
const SSE_SLOW_CAP = Math.max(1,
  parseInt(process.env.HIVE_DASHBOARD_SSE_SLOW_CAP, 10) || 4);
// Stream-class events are the cursor-carrying deltas; everything else
// (ticket-change, round-change, chat-change, …) is an idempotent refresh
// nudge and coalesces.
const STREAM_CLASS_EVENTS = new Set(['spawn-stream-event', 'spawn-stream-global']);

function sseState(res) {
  if (!res._hiveSSE) {
    res._hiveSSE = { slow: false, pending: new Map(), drops: 0,
                     coalesced: 0, stalledWrites: 0 };
  }
  return res._hiveSSE;
}

function sseDropClient(res) {
  sseClients.delete(res);
  try { res.destroy(); } catch {}
}

// Flush the coalesced backlog on 'drain'. A write that reports full again
// re-marks slow and leaves the remainder queued for the next drain — the
// msg that returned false is already buffered, so it is NOT re-queued.
function sseFlushPending(res) {
  if (!sseClients.has(res)) return;
  const st = res._hiveSSE;
  if (!st) return;
  st.slow = false;
  for (const [event, msg] of Array.from(st.pending.entries())) {
    st.pending.delete(event);
    let ok;
    try { ok = res.write(msg); } catch { sseDropClient(res); return; }
    if (ok === false) {
      st.slow = true;
      res.once('drain', () => sseFlushPending(res));
      return;
    }
  }
}

function broadcastSSE(event, data) {
  const msg = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
  const streamClass = STREAM_CLASS_EVENTS.has(event);
  for (const res of sseClients) {
    try {
      const st = sseState(res);
      if (st.slow) {
        if (streamClass) { st.drops++; continue; }  // gap-detect → resync
        st.pending.set(event, msg);                  // ≤1 queued per class
        st.coalesced++;
        continue;
      }
      const ok = res.write(msg);
      if (ok === false) {
        st.slow = true;
        res.once('drain', () => sseFlushPending(res));
        // msg is buffered — do NOT re-queue it.
      } else {
        st.stalledWrites = 0;
      }
    } catch { sseDropClient(res); }
  }
}

// T2 (0.22): the per-spawn push — `spawn-stream-event` with the DELTA
// since this process last pushed for the file (streamPushCursor), so
// a second append carries only the new lines (no resend). `from` +
// `next` let the client slice away any overlap after a server restart
// (the cursor is process state; the client's wire cursor is truth).
function pushStreamDelta(companyDir, spawnId) {
  try {
    const file = path.join(companyDir, 'logs', 'streams', spawnId + '.jsonl');
    const r = readStreamLinesBounded(file);
    if (!r) return;
    const lines = r.lines;
    const from = streamPushCursor[spawnId] || 0;
    if (lines.length <= from) return;
    const events = [];
    for (let i = from; i < lines.length; i++) events.push(parseStreamLine(lines[i]));
    // The cursor advances only AFTER the broadcast succeeds — a throw
    // mid-broadcast retries the same window next push, never skips.
    broadcastSSE('spawn-stream-event', {
      spawn_id: spawnId,
      from: from,
      events: events,
      next: lines.length,
      total: lines.length,
      time: new Date().toISOString(),
    });
    streamPushCursor[spawnId] = lines.length;
  } catch {}
  // Runs from a setTimeout: a throw here is an uncaught exception that
  // kills the server. The wire cursor endpoints are the truth; a missed
  // push is caught by the client's reconnect catch-up.
}

// T2 (0.22): the global push — `spawn-stream-global`. The time-ordered
// merge across spawn files moves SERVER-SIDE (the same shape as
// /api/spawns/global-stream: meta from logs/active/, wrapped events,
// sort by started_ts then line): the client's global-stream poll is
// replaced as the LIVE path and demoted to open / reconnect catch-up.
// active_count tracks the registry create / remove (read at push time).
function pushGlobalDelta(companyDir) {
  try { _pushGlobalDelta(companyDir); } catch {}
}

function _pushGlobalDelta(companyDir) {
  const activeDir = path.join(companyDir, 'logs', 'active');
  const registryMeta = {};
  try {
    for (const f of fs.readdirSync(activeDir)) {
      if (!f.endsWith('.json')) continue;
      try {
        const rec = JSON.parse(fs.readFileSync(path.join(activeDir, f), 'utf8'));
        // The same fallback chain as /api/spawns/active — 0.20 orphan
        // records (id only) stay addressable.
        const sid = rec.spawn_id || rec.id || path.basename(f, '.json');
        if (sid) {
          registryMeta[sid] = { agent: rec.agent, dept: rec.dept,
            role: rec.role, ticket: rec.ticket,
            started_ts: rec.started_ts || 0 };
        }
      } catch {}
    }
  } catch {}
  // Copy, don't alias: the cursor loop below adds completed-spawn
  // fallbacks to `meta`, and active_count must count the REGISTRY only.
  const meta = Object.assign({}, registryMeta);
  // Spawns that COMPLETED mid-flight stay pushable: the endpoint keeps
  // their tail alive via the CLIENT's cursor loop; the push has its own
  // cursor loop to do the same (a record removed before its final lines
  // were pushed would otherwise drop that tail until a reconnect).
  for (const sid of Object.keys(globalPushCursor)) {
    if (!meta[sid]) meta[sid] = { agent: '?', dept: '?', role: '?',
      ticket: null, started_ts: 0 };
  }
  const all = [];
  const newCursor = {};
  for (const sid of Object.keys(meta)) {
    const r = readStreamLinesBounded(
      path.join(companyDir, 'logs', 'streams', sid + '.jsonl'));
    const lines = r ? r.lines : [];
    const start = globalPushCursor[sid] || 0;
    for (let i = start; i < lines.length; i++) {
      all.push({
        spawn_id: sid,
        line: i,
        agent: meta[sid].agent,
        dept: meta[sid].dept,
        role: meta[sid].role,
        ticket: meta[sid].ticket,
        event: parseStreamLine(lines[i]),
      });
    }
    newCursor[sid] = lines.length;
  }
  if (!all.length) return;
  // Sort by spawn started_ts then line index — the endpoint's roughly-
  // chronological interleave (per-event timestamps are not universal).
  all.sort((a, b) => {
    const ta = (meta[a.spawn_id] && meta[a.spawn_id].started_ts) || 0;
    const tb = (meta[b.spawn_id] && meta[b.spawn_id].started_ts) || 0;
    if (ta !== tb) return ta - tb;
    return a.line - b.line;
  });
  let total = 0;
  for (const sid of Object.keys(newCursor)) total += newCursor[sid];
  // The cursors swap in only AFTER the broadcast succeeds — a throw
  // mid-broadcast retries the same window next push, never skips.
  broadcastSSE('spawn-stream-global', {
    events: all,
    next: Buffer.from(JSON.stringify(newCursor)).toString('base64'),
    total: total,
    active_count: Object.keys(registryMeta).length,
    time: new Date().toISOString(),
  });
  globalPushCursor = newCursor;
}

function setupWatchers(companyDir) {
  // Clean up old watchers
  for (const w of fileWatchers) try { w.close(); } catch {}
  fileWatchers = [];
  if (!companyDir) return;

  // Pre-create the canonical subdirs we want to watch. fs.watch can only
  // attach to existing paths, and many of these (sprints/, logs/streams/,
  // them empty here lets watchers attach now so the very first daemon
  // write fires an SSE event without needing a re-scan.
  for (const sub of ['sprints/history', 'logs/streams', 'logs/active', 'reports']) {
    const p = path.join(companyDir, sub);
    try { fs.mkdirSync(p, { recursive: true }); } catch {}
  }

  // Per-event debounce windows. Most events collapse rapid bursts at 500 ms
  // (ticket moves, sprint state, roster edits — all human-paced writes where
  // sub-second redundancy is pure overhead). Stream and cycle log files are
  // different: they're append-only, written by the agent harness / sprint-lifecycle at
  // many-events-per-second, and the client's cursor-based fetch with an
  // in-flight guard naturally serializes refreshes. A 500 ms debounce on
  // these channels swallows everything between the first and last event of
  // each burst (e.g., a tool_use + tool_result pair landing in the same
  // ~100 ms as the assistant message that triggered them) — the user only
  // sees the leading edge and assumes "only assistant events fire a refresh."
  // Drop their debounce to 50 ms to keep coalescing micro-bursts without
  // hiding intra-burst events.
  // Ticket status dirs, local to this module (NOT imported from
  // api/handlers.js, which requires THIS module for sseClients /
  // broadcastSSE — a top-level import back would bind the partially
  // initialised circular exports and read STATUSES as undefined, the
  // ReferenceError that made setupWatchers throw for any company with a
  // department ticket board).
  const TICKET_STATUSES = ['backlog', 'sprint-current', 'in-progress',
                           'in-review', 'done'];
  const DEBOUNCE_FAST = { 'spawn-stream-change': true, 'cycle-change': true, 'log-change': true };
  const debounce = {};
  function emit(event, key, payload) {
    const k = event + ':' + key;
    if (debounce[k]) return;
    debounce[k] = true;
    const ttl = DEBOUNCE_FAST[event] ? 50 : 500;
    setTimeout(() => { delete debounce[k]; }, ttl);
    broadcastSSE(event, { ...payload, time: new Date().toISOString() });
  }
  function watchDir(dir, event, keyPrefix, extraFields) {
    if (!fs.existsSync(dir)) return;
    try {
      const w = fs.watch(dir, (ev, fn) => emit(event, keyPrefix + '/' + (fn || ''),
        { event: ev, file: fn, ...(extraFields || {}) }));
      fileWatchers.push(w);
    } catch {}
  }
  // watchFile watches a single file by name within its parent directory.
  // Using the parent-dir watcher (rather than fs.watch(file)) lets us catch
  // both creation and modification — important because processes.json,
  // sprints/current.json, etc. don't exist until daemons start, and we
  // don't want to re-run setupWatchers on every connect.
  function watchFile(file, event, keyPrefix, extraFields) {
    const dir = path.dirname(file);
    const basename = path.basename(file);
    if (!fs.existsSync(dir)) return;
    try {
      const w = fs.watch(dir, (ev, fn) => {
        if (fn !== basename) return;
        emit(event, keyPrefix, { event: ev, file: basename, ...(extraFields || {}) });
      });
      fileWatchers.push(w);
    } catch {}
  }

  // ── Tickets (per-dept, per-status) ────────────────────────────────────
  const deptDir = path.join(companyDir, 'departments');
  if (fs.existsSync(deptDir)) {
    for (const dept of fs.readdirSync(deptDir)) {
      const ticketBase = path.join(deptDir, dept, 'tickets');
      if (fs.existsSync(ticketBase)) {
        for (const status of [...TICKET_STATUSES, 'archive']) {
          watchDir(path.join(ticketBase, status), 'ticket-change', dept + '/' + status,
                   { department: dept });
        }
      }
      // Per-dept reports drive the report-change SSE event.
      watchDir(path.join(deptDir, dept, 'reports'), 'report-change', 'dept:' + dept,
               { department: dept, scope: 'department' });
    }
  }

  // ── Chat ──────────────────────────────────────────────────────────────
  watchDir(path.join(companyDir, 'chat'), 'chat-change', 'chat');

  // ── Logs ──────────────────────────────────────────────────────────────
  // Generic log-change for the dir; cycle-change for the three specific
  // logs the activity panel cares about; spawn-stream-change for per-spawn
  // stream files under logs/streams/.
  const logDir = path.join(companyDir, 'logs');
  watchDir(logDir, 'log-change', 'logs');
  watchFile(path.join(logDir, 'cycles.jsonl'),     'cycle-change', 'cycles');
  watchFile(path.join(logDir, 'spawns.log'),       'cycle-change', 'spawns');
  watchFile(path.join(logDir, 'sprint-lifecycle.log'), 'cycle-change', 'sprint-lifecycle');
  // ── Stream files: the legacy nudge AND the push (T2, 0.22) ────────
  // The nudge (spawn-stream-change, immediate + 50 ms suppression) is
  // UNCHANGED — the activity table's Events column / live total still
  // ride the spawns/active poll on it. The push is a TRAILING 50 ms
  // debounce per file: a micro-burst of writes coalesces into ONE delta
  // read + ONE broadcast, not one push per line; the delta is per-file
  // (streamPushCursor) so no line is ever resent.
  {
    const streamsDir = path.join(logDir, 'streams');
    const pushTimers = {};
    function scheduleStreamPush(spawnId, dir) {
      if (pushTimers[spawnId]) return;
      pushTimers[spawnId] = setTimeout(() => {
        delete pushTimers[spawnId];
        pushStreamDelta(dir, spawnId);
        pushGlobalDelta(dir);
      }, 50);
      if (pushTimers[spawnId].unref) pushTimers[spawnId].unref();
    }
    if (fs.existsSync(streamsDir)) {
      try {
        const w = fs.watch(streamsDir, (ev, fn) => {
          if (!fn) return;
          try {
            emit('spawn-stream-change', 'streams/' + fn, { event: ev, file: fn });
            if (fn.endsWith('.jsonl'))
              scheduleStreamPush(fn.slice(0, -'.jsonl'.length), companyDir);
          } catch {}
          // A watcher-callback throw is an UNCAUGHT exception that kills
          // the whole server process — the nudge and the push stay live
          // no matter what a single read goes wrong on.
        });
        fileWatchers.push(w);
      } catch {}
    }
  }
  // T2 (0.21): the spawn registry (logs/active/<id>.json) — a spawn
  // STARTING or STOPPING is an event of its own: 0.20 only updated the
  // activity list on the next unrelated event, and nothing refreshed the
  // processes or roster views from a spawn start/stop at all.
  watchDir(path.join(logDir, 'active'),            'spawn-registry-change', 'active');

  // ── Processes (active agent spawns + daemon registry) ─────────────────
  watchFile(path.join(companyDir, 'processes.json'), 'process-change', 'processes');

  // ── Sprint state ──────────────────────────────────────────────────────
  watchFile(path.join(companyDir, 'sprints', 'current.json'), 'sprint-change', 'current');
  watchDir(path.join(companyDir, 'sprints', 'history'),       'sprint-change', 'history');


  // ── Reports (top-level + marketing/output) ────────────────────────────
  watchDir(path.join(companyDir, 'reports'), 'report-change', 'reports',
           { scope: 'global' });
  watchDir(path.join(path.dirname(companyDir), 'marketing', 'output'), 'report-change',
           'marketing/output', { scope: 'marketing' });

  // ── Roster + org chart ────────────────────────────────────────────────
  watchFile(path.join(companyDir, 'roster.json'),    'roster-change', 'roster');
  watchFile(path.join(companyDir, 'org-chart.json'), 'roster-change', 'org-chart');

  // ── T3 (0.22): the Git view sees what the repo is doing ──────────────
  // The panel (showGit) renders the repo's ref state and the worktrees
  // (dirty / changedFiles per worktree). 0.21 refreshed it only from
  // ticket-change — and even that wiring was dead: the git view never
  // registered a refresher, so refreshActive('git') no-oped and an agent
  // commit left the worktree panel stale until a navigation. The panel
  // reads three places, all watched here:
  //   .git/HEAD          — branch moves (checkout / switch)
  //   .git/refs/heads/   — commit / branch updates (a commit rewrites the
  //                        checked-out branch's ref file)
  //   .worktrees/<TID>/  — file writes in a ticket worktree (the $PROJECT_
  //                        ROOT/.worktrees/$TID convention — no new layout).
  // All three fire the ONE git-change event under the SHARED emit key
  // 'git', so a burst (a commit + the index churn around it) coalesces
  // into one refresh at the 500 ms slow-class window — git state moves
  // slower than stream events (the fast class).
  {
    const root = path.dirname(companyDir);
    const gitDir = path.join(root, '.git');
    watchFile(path.join(gitDir, 'HEAD'), 'git-change', 'git');
    watchDir(path.join(gitDir, 'refs', 'heads'), 'git-change', 'git');
    const wtRoot = path.join(root, '.worktrees');
    if (fs.existsSync(wtRoot)) {
      const watchedWt = {};
      function watchWtSub(name) {
        if (!name || watchedWt[name]) return;
        const sub = path.join(wtRoot, name);
        try {
          if (!fs.statSync(sub).isDirectory()) return;
        } catch { return; }
        try {
          const w = fs.watch(sub, (ev, fn) => emit('git-change', 'git',
            { event: ev, file: 'worktree/' + name + '/' + (fn || ''),
              scope: 'worktree' }));
          fileWatchers.push(w);
          watchedWt[name] = w;
        } catch {}
      }
      for (const name of fs.readdirSync(wtRoot)) watchWtSub(name);
      try {
        // The parent watcher: a NEW worktree directory (tickets pick one
        // up as they go in-progress) attaches itself on creation, and the
        // creation is itself a git change for the panel.
        const w = fs.watch(wtRoot, (ev, fn) => {
          if (fn) watchWtSub(fn);
          emit('git-change', 'git', { event: ev, file: fn || '',
            scope: 'worktree' });
        });
        fileWatchers.push(w);
      } catch {}
    }
  }
}

// T2 (0.21): keepalive heartbeat — a byteless idle pipe is a dead pipe (proxies
// and browsers give up silently; EventSource fires onerror, not onopen).
const HB_SECS = Math.max(1, parseInt(process.env.HIVE_DASHBOARD_SSE_HB_SECS, 10) || 15);
let heartbeatTimer = null;
// S2: one heartbeat tick, extracted so the slow-client driver can run it
// synchronously instead of waiting on wall-clock intervals.
function sseHeartbeatTick() {
  const line = ': hb ' + new Date().toISOString() + '\n\n';
  for (const res of sseClients) {
    try {
      const st = sseState(res);
      // Heartbeats KEEP flowing even to slow clients — they are the
      // liveness probe; a write that reports full counts toward the cap.
      const ok = res.write(line);
      if (ok === false) {
        if (!st.slow) {
          st.slow = true;
          res.once('drain', () => sseFlushPending(res));
        }
        st.stalledWrites++;
        if (st.stalledWrites >= SSE_SLOW_CAP) sseDropClient(res);
      } else {
        st.stalledWrites = 0;
      }
    } catch { sseDropClient(res); }
  }
}
function startHeartbeat() {
  if (heartbeatTimer) return;
  heartbeatTimer = setInterval(sseHeartbeatTick, HB_SECS * 1000);
  if (heartbeatTimer.unref) heartbeatTimer.unref();
}
// S2: exported slow-client state for the driver/ops — aggregates over the
// LIVE client set only (destroyed/closed clients are already removed).
function sseSlowStats() {
  let clients = 0, slow = 0, pending = 0, drops = 0, coalesced = 0, stalled = 0;
  for (const res of sseClients) {
    clients++;
    const st = res._hiveSSE;
    if (!st) continue;
    if (st.slow) slow++;
    pending += st.pending.size;
    drops += st.drops;
    coalesced += st.coalesced;
    if (st.stalledWrites > 0) stalled++;
  }
  return { clients, slow, pending, drops, coalesced, stalled, cap: SSE_SLOW_CAP };
}
module.exports = { sseClients, broadcastSSE, setupWatchers, startHeartbeat,
                   readStreamLinesBounded, readLogTail, readStats, resetReadStats,
                   sseHeartbeatTick, sseSlowStats, SSE_SLOW_CAP };
