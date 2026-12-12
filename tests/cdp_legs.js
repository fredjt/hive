#!/usr/bin/env node
'use strict';
// tests/cdp_legs.js — T5 (0.22): the standing headless-browser gate for
// the 0.21+ dashboard floor.
//
// The 0.21 cut receipt proved the headless legs ONCE (a manual chromium
// session — Watch on a live spawn, Watch Global, refresh-stays, the
// gh-absent diagnostic). A receipt is evidence, not a gate: this script
// is the standing proof, run in CI (the browser-legs job in
// .github/workflows/ci.yml) against the RUNNER'S Chrome — the job
// installs nothing browser-related (the zero-dependency posture is a
// contract, pinned in tests/test_dashboard.py), and this driver uses
// NODE BUILTINS ONLY: fetch (the DevTools HTTP surface), the built-in
// WebSocket (the CDP channel, node >= 22), child_process (the browser
// launch), fs (the simulated company writes). No npm, no puppeteer, no
// build step — the same posture as the rest of the tree's test surface.
//
// The server is the REAL dashboard (node lib/dashboard/server.js) over a
// COPY of the C2 fixture tree (the _copy_project shape — the committed
// tree stays pristine; the simulated writes go to the copy). Two
// servers run in parallel: the main one (full PATH — CI's runner has gh)
// and the gh-absent one (a PATH without gh — the diagnostic leg needs
// the failure, and the runner's /usr/local/bin/gh must not leak in).
//
// Legs (a SUPERSET of the 0.21 receipt's leg set — the receipts keep
// the before/after figures as evidence, these are the gates):
//   L1 transport-live   on an IDLE company the live indicator reaches
//                       'live' at page load (0.21 T2: the response head
//                       + ': connected' arrive at connect; the heartbeat
//                       keeps the pipe warm).
//   L2 spawn-push       #/activity/spawn/<id> on a SIMULATED live
//                       spawn — the viewer's event count climbs when a
//                       new line lands in the stream file (0.22 T2: the
//                       event rides the SSE push; the reader never
//                       navigates or reloads).
//   L3 reload-stays     reload from #/github stays on #/github (0.21 T4:
//                       hash routing + rehydration — a refresh keeps the
//                       user where they are).
//   L4 chat-pill        a message arrives while the reader is scrolled
//                       up in a DEEP-LINKED channel — the 'N new — jump
//                       to the latest' pill appears (0.22 T3; the
//                       deep-link entry pins the 0.22 T5 view-identity
//                       fix — a refreshed chat tab is a deep link).
//   L5 gh-absent-diag   a server whose PATH has no gh renders the
//                       diagnostic block (the failing check named + the
//                       fix), not two empty tables (0.21 T3).
//   L6 log-deep-link    a DEEP-LINKED #/logs/<file> viewer receives a
//                       live append (0.22 T5 view-identity fix, the
//                       logs face — the refresh path is a deep link).
//   L7 gap-resync       a DROPPED stream delta (client cursor behind the
//                       server's) triggers the wire resync: the viewer
//                       refetches from its own cursor and its count
//                       climbs to the file truth — no permanent gap
//                       (S2, 0.24).
//   L8 render-coalesce  a burst of stream pushes inside ONE animation
//                       frame produces exactly ONE render (the exposed
//                       window.__streamRenders counter), while every
//                       event still lands in the model (S2, 0.24).
//   L9 rounds-drill      a DEEP-LINKED #/rounds/<rid> detail renders its
//                       entries, survives a reload (the rehydration
//                       contract on the rounds face), and the face's
//                       back button returns to the list (S4, 0.24).
//   L10 ticket-pipeline  the seeded IT-0002 ticket (10 round entries
//                       across rounds 008/009/010) shows its Pipeline
//                       rows in the modal — S3's face pinned in a
//                       browser (S4, 0.24).
//   L11 log-large-window a synthetic 250-line log deep-linked shows the
//                       LAST 200 lines (line 50 out, line 51 in) under
//                       the TRUE total — S1's windowed log face pinned
//                       at scale (S4, 0.24).
//
// Usage:
//   node tests/cdp_legs.js --chrome <path-to-chrome> \
//     --base http://127.0.0.1:PORT   (the main server, full PATH)
//     --ghbase http://127.0.0.1:PORT (the gh-absent server)
//     --company <dir>                (a COPY of the C2 fixture tree)
//
// Exit 0 = every leg passed; 1 = any leg failed (the failure says what
// was waited for, how long, and what the page showed instead).

const fs = require('fs');
const path = require('path');
const net = require('net');
const { spawn } = require('child_process');

// ── args ────────────────────────────────────────────────────────────────
const args = process.argv.slice(2);
const arg = (name) => {
  const i = args.indexOf(name);
  return i >= 0 && i + 1 < args.length ? args[i + 1] : null;
};
const CHROME = arg('--chrome');
const BASE = arg('--base');
const GHBASE = arg('--ghbase');
const COMPANY = arg('--company');
if (!CHROME || !BASE || !GHBASE || !COMPANY) {
  console.error('bad arguments — need --chrome, --base, --ghbase, --company');
  console.error('see the header of tests/cdp_legs.js');
  process.exit(2);
}
// Fresh id per run: the server's per-spawn push cursor is PROCESS state
// (T2, 0.22 — a restart resets it, the client's wire cursor is truth).
// Reusing a fixed id against a long-lived server (a dev-box rerun) makes
// the cursor stale after the leg's truncating rewrite (lines <= cursor:
// no push), so the id must be new every run.
const SID = 'cdp-leg-spawn-' + Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ── Chrome + CDP (node builtins only) ──────────────────────────────────
async function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
    s.on('error', reject);
  });
}

async function launchChrome() {
  const port = await freePort();
  // /tmp, not os.tmpdir(): Chrome's SingletonSocket lives in the profile
  // dir and the path is UNIX-socket limited (~108 chars) — a deep TMPDIR
  // (this dev box's is <repo>/unsloth-tmp) makes the launch FATAL with
  // 'Socket path too long'. /tmp is the short, POSIX-guaranteed prefix.
  const profile = fs.mkdtempSync('/tmp/cdp-legs-');
  const chromeErr = [];
  const child = spawn(CHROME, [
    '--headless',
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    `--remote-debugging-port=${port}`,
    '--remote-allow-origins=*',
    `--user-data-dir=${profile}`,
    '--window-size=1280,900',
    '--lang=en-US',
    'about:blank',
  ], {
    stdio: ['ignore', 'ignore', 'pipe'],
    // Chrome's process-singleton socket derives from TMPDIR even when
    // --user-data-dir is set, and the path is UNIX-socket limited
    // (~108 chars): a deep TMPDIR (this dev box's is <repo>/unsloth-tmp)
    // makes the launch FATAL with 'Socket path too long'. /tmp is the
    // short, POSIX-guaranteed prefix (the CI runner's TMPDIR is short
    // already — the override is a no-op there).
    env: { ...process.env, TMPDIR: '/tmp' },
  });
  child.stderr.on('data', (d) => {
    chromeErr.push(d);
    if (chromeErr.length > 50) chromeErr.shift();
  });
  const dtUrl = `http://127.0.0.1:${port}`;
  const t0 = Date.now();
  let info = null;
  while (!info && Date.now() - t0 < 60000) {
    try {
      const r = await fetch(dtUrl + '/json/version');
      if (r.ok) info = await r.json();
    } catch {}
    if (!info) await sleep(250);
  }
  if (!info) {
    child.kill('SIGKILL');
    throw new Error('Chrome DevTools endpoint never came up — '
      + Buffer.concat(chromeErr).toString('utf8').slice(-2000));
  }
  return { child, profile, dtUrl };
}

async function newTab(dtUrl, url) {
  // Chrome >= 111 takes PUT for /json/new (GET is the cross-origin
  // shape); fall back to GET for older builds.
  let r = await fetch(dtUrl + '/json/new?' + encodeURIComponent(url),
                      { method: 'PUT' });
  if (!r.ok) r = await fetch(dtUrl + '/json/new?' + encodeURIComponent(url));
  if (!r.ok) throw new Error('failed to open a DevTools tab (HTTP ' + r.status + ')');
  return r.json();
}

class CDP {
  constructor() {
    this.ws = null; this.seq = 0;
    this.pending = new Map(); this.listeners = new Map();
  }
  static async connect(wsUrl) {
    const c = new CDP();
    await new Promise((resolve, reject) => {
      c.ws = new WebSocket(wsUrl);
      c.ws.addEventListener('open', () => resolve());
      c.ws.addEventListener('error', () =>
        reject(new Error('CDP websocket failed to open: ' + wsUrl)));
    });
    c.ws.addEventListener('message', (m) => c._onMessage(String(m.data)));
    await c.send('Page.enable');
    await c.send('Runtime.enable');
    return c;
  }
  _onMessage(text) {
    let msg;
    try { msg = JSON.parse(text); } catch { return; }
    if (msg.id !== undefined && this.pending.has(msg.id)) {
      const p = this.pending.get(msg.id);
      this.pending.delete(msg.id);
      clearTimeout(p.timer);
      if (msg.error) p.reject(new Error(msg.error.message));
      else p.resolve(msg.result);
    } else if (msg.method) {
      const ls = this.listeners.get(msg.method) || [];
      for (const l of ls) { try { l(msg.params || {}); } catch {} }
    }
  }
  send(method, params) {
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error('CDP timeout on ' + method));
      }, 30000);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params: params || {} }));
    });
  }
  on(method, fn) {
    const ls = this.listeners.get(method) || [];
    ls.push(fn); this.listeners.set(method, ls);
  }
  async eval(expression) {
    const r = await this.send('Runtime.evaluate',
                              { expression, returnByValue: true });
    if (r.exceptionDetails) {
      const d = r.exceptionDetails;
      throw new Error('page eval threw: '
        + (d.exception && d.exception.description || d.text || 'unknown')
          .slice(0, 300));
    }
    return r.result ? r.result.value : undefined;
  }
  close() { try { this.ws.close(); } catch {} }
}

// ── leg machinery ───────────────────────────────────────────────────────
const results = [];
let ACTIVE_CDP = null;  // main() sets it — the leg() failure diagnostic needs it

async function waitFor(label, probe, timeout = 25000, interval = 250) {
  const t0 = Date.now();
  let last = null;
  while (Date.now() - t0 < timeout) {
    try { last = await probe(); } catch (e) { last = 'probe error: ' + e.message; }
    if (last) return last;
    await sleep(interval);
  }
  throw new Error(`${label}: timeout after ${((Date.now() - t0) / 1000).toFixed(1)}s — last probe: ${JSON.stringify(last)}`);
}

async function leg(name, fn) {
  const t0 = Date.now();
  try {
    const detail = await fn();
    results.push({ name, ok: true, ms: Date.now() - t0, detail: detail || '' });
    console.log(`LEG ${name.padEnd(16)} PASS (${((Date.now() - t0) / 1000).toFixed(1)}s)${detail ? '  ' + detail : ''}`);
  } catch (e) {
    results.push({ name, ok: false, ms: Date.now() - t0, detail: e.message });
    let diag = '';
    if (ACTIVE_CDP) {
      try {
        const d = await ACTIVE_CDP.eval(
          "(function(){var c=document.getElementById('content');return JSON.stringify({href:location.href,view:(typeof activeView!=='undefined')?activeView:'?',head:c?c.textContent.slice(0,140):null})})()");
        diag = '  | page: ' + String(d).slice(0, 240);
      } catch (_) {}
    }
    console.log(`LEG ${name.padEnd(16)} FAIL (${((Date.now() - t0) / 1000).toFixed(1)}s)  ${e.message}${diag}`);
  }
}

// ── main ────────────────────────────────────────────────────────────────
// ── watcher canary ─────────────────────────────────────────────────────
// Proves the main server is watching THIS tree before any leg may
// measure a file event. Two traps produce the otherwise-inexplicable
// "all file-event legs time out" shape: (a) a server launched with a
// --dir different from --company; (b) the watched tree REPLACED after
// the server started (rm -rf + cp -r, a dev-box fixture refresh) —
// fs.watch binds to the directory's INODE, so the recreated dir is
// invisible to the old watch. The canary writes a throwaway stream file
// and listens on the SSE endpoint for the watcher's event; a stale or
// mismatched watch never answers, and the run dies with a named cause
// instead of three 25-second leg timeouts.
async function canaryWatch(company) {
  const streamsDir = path.join(company, 'logs', 'streams');
  fs.mkdirSync(streamsDir, { recursive: true });
  const canaryFile = path.join(streamsDir, 'cdp-canary-' + Date.now() + '.jsonl');
  const seen = [];
  const ctrl = new AbortController();
  const reader = (await fetch(BASE + '/api/events',
                              { signal: ctrl.signal })).body.getReader();
  let buf = '';
  const drain = (async () => {
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += Buffer.from(value).toString();
        let i;
        while ((i = buf.indexOf('\n\n')) >= 0) {
          const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
          const m = chunk.match(/^event: (.+)$/m);
          if (m) seen.push(m[1]);
        }
      }
    } catch {}
  })();
  fs.writeFileSync(canaryFile,
    JSON.stringify({ type: 'system', subtype: 'init', spawn_id: 'cdp-canary' }) + '\n');
  const t0 = Date.now();
  while (!seen.length && Date.now() - t0 < 10000) await sleep(200);
  ctrl.abort();
  try { fs.unlinkSync(canaryFile); } catch {}
  drain.catch(() => {});
  if (!seen.length) {
    throw new Error('the watcher canary got no SSE event in 10 s — the '
      + 'server is not watching this tree: it was launched with a --dir '
      + 'different from --company, or the tree was REPLACED (rm -rf + cp) '
      + 'after the server started (fs.watch binds to the inode). Restart '
      + 'the server against the copy that will be tested.');
  }
  return seen.slice(0, 3).join(' + ');
}

async function main() {
  const chrome = await launchChrome();
  let cdp = null;
  try {
    // Both servers must be up before the first leg touches them.
    for (const [label, base] of [['main', BASE], ['gh-absent', GHBASE]]) {
      await waitFor(`server ${label} answers /api/status`, async () => {
        const r = await fetch(base + '/api/status');
        return r.ok ? true : null;
      }, 30000);
    }
    // T5: driver-side baseline for the endpoint the deep-link leg
    // depends on — a DIRECT fetch of /api/logs with no Chrome in the
    // loop. If this responds, a runner-side leg hang lives in the
    // browser's connection handling, not the server; if it hangs, the
    // server is at fault.
    {
      const t0 = Date.now();
      try {
        const r = await fetch(BASE + '/api/logs');
        const j = await r.json();
        console.log('API-LOGS direct: ' + r.status + ' ' +
          (Array.isArray(j) ? j.length + ' entries' : 'weird shape') +
          ' in ' + (Date.now() - t0) + 'ms');
      } catch (e) {
        console.log('API-LOGS direct FAILED after ' + (Date.now() - t0) +
          'ms: ' + e.name + ' ' + e.message);
      }
    }
    // The canary must pass before any leg may measure a file event.
    {
      const saw = await canaryWatch(COMPANY);
      console.log('CANARY watch alive  saw: ' + saw);
    }
    const tab = await newTab(chrome.dtUrl, BASE + '/?leg=open#/dashboard');
    cdp = await CDP.connect(tab.webSocketDebuggerUrl);
    ACTIVE_CDP = cdp;
    // T5 (0.22): page-level exception capture — the deep-link leg's
    // failure signature ('Loading logs...' with no content) is
    // INDISTINGUISHABLE between a hung fetch and a boot-time exception
    // until something says which; exceptionThrown names it.
    const pageErrors = [];
    cdp.on('Runtime.exceptionThrown', (p) => {
      const d = p.exceptionDetails || {};
      const desc = (d.exception && d.exception.description) || d.text || 'unknown';
      pageErrors.push(desc.slice(0, 300));
      if (pageErrors.length > 5) pageErrors.shift();
    });

    // The chat leg's history, appended BEFORE any page opens: the
    // resulting chat-change (500 ms debounce) must die with zero clients
    // attached — if it fired while the chat page was booting, it would
    // race the page's first render (a concurrent showChannel), and the
    // scrolled-up reader's position is what the leg measures.
    {
      const cf = path.join(COMPANY, 'chat', 'engineering.md');
      let raw = fs.readFileSync(cf, 'utf8');
      const hist = [];
      for (let i = 1; i <= 30; i++) {
        hist.push('---\n\n**[2026-11-04T11:' + String(Math.floor(i / 60)).padStart(2, '0') + ':' + String(i % 60).padStart(2, '0') + ':00Z] ic-engineer-history**\nHistory row ' + i + ' for the CDP chat leg — long enough to be a real transcript line.');
      }
      fs.appendFileSync(cf, (raw.endsWith('\n') ? '' : '\n') + hist.join('\n') + '\n');
    }

    // S4 (0.24): the ticket-pipeline leg's fixture. IT-0002 already
    // carries 10 round entries across rounds 008/009/010 — the
    // Pipeline face aggregates exactly those; the board needs the
    // ticket ENTITY to exist so the modal opens the way an operator
    // opens it (a card click), not through a back door.
    {
      const tkDir = path.join(COMPANY, 'departments', 'it', 'tickets', 'sprint-current');
      fs.mkdirSync(tkDir, { recursive: true });
      fs.writeFileSync(path.join(tkDir, 'IT-0002.json'), JSON.stringify({
        id: 'IT-0002',
        title: 'Fixture ticket with known round entries',
        status: 'sprint-current',
        type: 'feature',
        priority: 'high',
        target_department: 'it',
        created_at: '2026-11-01T00:00:00Z',
        comments: [],
      }, null, 2) + '\n');
    }

    // S4 (0.24): the big-log leg's synthetic file — 250 numbered
    // lines. The windowed read (S1) must show the LAST 200 (lines
    // 51..250) under the true total: line 50 out of the window,
    // line 51 in at the boundary.
    {
      const lines = [];
      for (let i = 1; i <= 250; i++) {
        lines.push('BIGFACE-LINE-' + String(i).padStart(3, '0') +
          ' synthetic line ' + i + ' for the S1 window pin.');
      }
      fs.writeFileSync(path.join(COMPANY, 'logs', 'big-face.log'), lines.join('\n') + '\n');
    }

    // nav: a unique QUERY per leg forces a FULL load (a hash-only change
    // would be a same-document jump — fine for routing, wrong for the
    // isolation these legs need: fresh page state, fresh SSE connection).
    async function nav(legName, base, hash) {
      const url = base + '/?leg=' + legName + hash;
      // S2 (0.24): close the PREVIOUS leg's EventSource before navigating.
      // Chrome's per-host pool is 6 sockets, and a replaced document's SSE
      // connection does not always die promptly with it in headless (the
      // discarded renderer can linger holding the socket established on
      // BOTH sides). With enough legs on one tab the pool saturates and the
      // next leg's fetches queue behind 6 held sockets — the page loads,
      // activeView is set, but the first await (api('chat')) never returns
      // and the content stays EMPTY while the server answers the same URL
      // in milliseconds (observed: chat-pill's /api/chat REQUESTED and
      // never answered at exactly cli=6 established; the suite passed with
      // fewer legs and failed deterministically with the S2 pair added).
      // Closing it here frees the socket deterministically; the old
      // document is discarded by the navigation that follows anyway.
      try {
        await cdp.eval('(function(){try{if(evtSource){evtSource.close();evtSource=null;}}catch(e){}return 1})()');
      } catch (_) { /* no document yet (first nav) — nothing to close */ }
      await cdp.send('Page.navigate', { url });
      // Wait for the COMMITTED navigation — not document.readyState:
      // on a fresh profile the first navigation to a new origin commits
      // late (the tab still reports about:blank / readyState 'complete'),
      // and polling state on the pre-navigation page reads nothing.
      await waitFor(`page ${legName} to commit`, async () => {
        const h = await cdp.eval('location.href');
        return h === url ? true : null;
      }, 45000);
      await sleep(300); // settle: checkStatus's async chain starts the boot
    }
    const content = async () => cdp.eval(
      "(function(){var el=document.getElementById('content');return el?el.textContent:null})()");

    // L1 — transport: the live indicator reaches 'live' at page load
    // on an IDLE company (the head + ': connected' arrive at connect;
    // the heartbeat keeps the byteless pipe alive).
    await leg('transport-live', async () => {
      await nav('transport', BASE, '#/dashboard');
      const live = await waitFor("the live indicator's 'live' state",
        async () => {
          const t = await cdp.eval(
            "(function(){var el=document.getElementById('live-indicator');return el?el.textContent:null})()");
          return (t && t.indexOf('live') !== -1 && t.indexOf('reconnecting') === -1) ? t : null;
        });
      return `indicator read '${live.trim()}'`;
    });

    // L5 — gh-absent: the diagnostic block names the failing check +
    // the fix (0.20 showed a warning badge over two empty tables).
    await leg('gh-absent-diag', async () => {
      await nav('ghdiag', GHBASE, '#/github');
      const t = await waitFor('the gh-absent diagnostic block', async () => {
        const c = await content();
        return (c && c.indexOf('GitHub sync is not working') !== -1) ? c : null;
      });
      for (const needle of ['gh on PATH', 'FAILED']) {
        if (t.indexOf(needle) === -1) {
          throw new Error('the diagnostic block is missing "' + needle + '" — ' +
            t.slice(0, 300));
        }
      }
      // The failing check depends on the HOST (all three faces measured):
      //   no gh on the restricted PATH       -> 'gh on PATH' FAILED
      //                                          (install: cli.github.com)
      //   gh present, unauthenticated (CI)   -> 'gh authenticated' FAILED
      //                                          (gh auth login)
      //   gh present + authed, no remote     -> 'origin remote configured'
      //                                          FAILED (git remote add)
      // Every face is the diagnostic block: a named failing check + an
      // actionable fix over the last-good state — not two empty tables.
      const fix = ['install: https://cli.github.com', 'gh auth login',
                   'git remote add origin'];
      if (!fix.some((f) => t.indexOf(f) !== -1)) {
        throw new Error('the diagnostic block names no actionable fix — ' +
          t.slice(0, 300));
      }
      return 'named the failing check + the fix';
    });

    // L3 — routing: reload from #/github stays on #/github.
    await leg('reload-stays', async () => {
      await nav('routing', BASE, '#/github');
      await waitFor('the GitHub page (before reload)', async () => {
        const c = await content();
        return (c && c.indexOf('GitHub') !== -1) ? true : null;
      });
      await cdp.send('Page.reload', {});
      await waitFor('the GitHub page (after reload)', async () => {
        const rs = await cdp.eval('document.readyState');
        if (rs !== 'complete') return null;
        const c = await content();
        return (c && c.indexOf('GitHub') !== -1) ? true : null;
      }, 30000);
      const hash = await cdp.eval('location.hash');
      if (hash !== '#/github') {
        throw new Error('after reload the hash is ' + JSON.stringify(hash)
          + ' — the refresh threw the user off #/github');
      }
      return 'reloaded and stayed on #/github';
    });

    // L2 — push: the spawn viewer's event count climbs when a new line
    // lands in the stream file. The SIMULATED spawn: a tagged active
    // record (no pid — the liveness probe would EPERM on a borrowed
    // pid, so the record omits it and stays 'alive') + a stream file
    // with two events. The append is the push under test.
    const activeDir = path.join(COMPANY, 'logs', 'active');
    const streamsDir = path.join(COMPANY, 'logs', 'streams');
    fs.mkdirSync(activeDir, { recursive: true });
    fs.mkdirSync(streamsDir, { recursive: true });
    const streamFile = path.join(streamsDir, SID + '.jsonl');
    const initLines = [
      JSON.stringify({ type: 'system', subtype: 'init', spawn_id: SID,
        agent: 'ic-engineer-cdp', model: 'gpt-4o' }),
      JSON.stringify({ type: 'assistant', message: { content: [
        { type: 'text', text: 'Picking up CDP-LEG: working the rate limiter fix.' } ] } }),
    ];
    const pushLine = JSON.stringify({ type: 'result', subtype: 'success',
      is_error: false, num_turns: 2,
      result: 'CDP leg: the pushed line landed in the open viewer.' });
    fs.writeFileSync(path.join(activeDir, SID + '.json'), JSON.stringify({
      spawn_id: SID, id: SID, agent: 'ic-engineer-cdp', dept: 'backend',
      role: 'IC', ticket: 'CDP-LEG',
      started_ts: Math.floor(Date.now() / 1000),
      started_at: new Date().toISOString(),
    }));
    fs.writeFileSync(streamFile, initLines.join('\n') + '\n');

    const eventCount = async () => cdp.eval(
      "(function(){var el=document.getElementById('content');if(!el)return null;var m=el.textContent.match(/(\\d+)\\s+events/);return m?Number(m[1]):null})()");

    await leg('spawn-push', async () => {
      await nav('spawn', BASE, '#/activity/spawn/' + SID);
      const before = await waitFor('the spawn viewer at its initial count',
        async () => {
          const n = await eventCount();
          return n === initLines.length ? n : null;
        });
      fs.appendFileSync(streamFile, pushLine + '\n');
      const after = await waitFor('the event count to climb from the push',
        async () => {
          const n = await eventCount();
          return (n !== null && n > before) ? n : null;
        });
      return `viewer climbed ${before} -> ${after} events (no navigation)`;
    });

    // L7 — gap-resync (S2, 0.24): the server may DROP a stream delta for
    // a slow client; the client's cursor-gap detection must turn that
    // drop into a catch-up fetch. Simulated faithfully: after the viewer
    // is settled, truncate its model by one event+cursor (EXACTLY the
    // post-drop state — client one line behind the server cursor), then
    // append a real line. The next push carries from > client.next →
    // gap → refreshSpawnStream() → the fetch from the client's cursor
    // re-delivers the missed line(s) → count and cursor reach the file
    // truth. No permanent gap, no duplicate loss.
    await leg('gap-resync', async () => {
      await nav('gap-resync', BASE, '#/activity/spawn/' + SID);
      const settled = await waitFor('the viewer settled at the pushed count',
        async () => {
          const n = await eventCount();
          return (n === initLines.length + 1) ? n : null;
        });
      const snap = async () => JSON.parse(await cdp.eval(
        '(function(){return JSON.stringify({next:activityStream.next,'
        + 'len:activityStream.events.length,total:activityStream.total})})()'));
      const s0 = await snap();
      // Truncate the model by exactly one event + one cursor step — the
      // state a DROPPED delta leaves the client in: one line behind the
      // server's push cursor. Relative to the OBSERVED state, not an
      // assumed one (the settled total and the cursor can differ).
      await cdp.eval('(function(){activityStream.events.pop();activityStream.next--})()');
      const s1 = await snap();
      if (s1.next !== s0.next - 1 || s1.len !== s0.len - 1) {
        throw new Error('gap-resync: truncation did not stick: s0='
          + JSON.stringify(s0) + ' s1=' + JSON.stringify(s1));
      }
      const gapLine = JSON.stringify({ type: 'assistant',
        message: { content: [{ type: 'text', text: 'gap-resync probe line.' }] } });
      fs.appendFileSync(streamFile, gapLine + '\n');
      const fileTruth = settled + 1;
      let lastState = null;
      let after;
      try {
        after = await waitFor('the resync to close the gap', async () => {
          const o = await snap();
          lastState = o;
          return (o.next === fileTruth && o.len === fileTruth) ? o.len : null;
        });
      } catch (e) {
        throw new Error(e.message + ' | last state: ' + JSON.stringify(lastState)
          + ' s0=' + JSON.stringify(s0) + ' s1=' + JSON.stringify(s1));
      }
      const cnt = await eventCount();
      if (cnt !== fileTruth) {
        throw new Error('gap-resync: viewer shows ' + cnt
          + ' events, file truth is ' + fileTruth);
      }
      return `dropped delta resynced: cursor ${s1.next} -> ${after}, viewer at ${cnt} events (file truth)`;
    });

    // L8 — render-coalesce (S2, 0.24): N stream pushes inside ONE
    // animation frame must produce ONE render, not N. The burst is
    // dispatched synchronously inside a single eval task (rAF cannot
    // interleave), so the counter delta must be exactly 1 — while all
    // 30 events still land in the model (coalescing changes how OFTEN
    // we paint, never what we keep).
    await leg('render-coalesce', async () => {
      await nav('render-coalesce', BASE, '#/activity/spawn/' + SID);
      // waitFor returns the first TRUTHY probe value — the counter starts
      // at 0 (falsy), so wrap it in a string instead of returning the
      // number itself (that bug polled until timeout on a working counter).
      const r0s = await waitFor('the render counter exposed', async () => {
        const v = await cdp.eval(
          '(window.__streamRenders && typeof window.__streamRenders.spawn === "number") ? String(window.__streamRenders.spawn) : null');
        return v === null ? null : 'exposed ' + v;
      });
      const r0 = Number(r0s.split(' ')[1]);
      const burstFrom = await cdp.eval('(function(){'
        + 'var st=activityStream; var n0=st.next, t0=st.total;'
        + 'for(var i=0;i<30;i++){'
        + 'var ev={type:"assistant",message:{content:[{type:"text",text:"coalesce-probe "+i}]}};'
        + 'evtSource.dispatchEvent(new MessageEvent("spawn-stream-event",'
        + '{data:JSON.stringify({spawn_id:st.spawnId,from:n0+i,events:[ev],next:n0+i+1,total:t0+30})}));}'
        + 'return n0})()');
      await new Promise((r) => setTimeout(r, 300));
      const r1 = await cdp.eval('window.__streamRenders.spawn');
      const len = await cdp.eval('activityStream.events.length');
      const delta = r1 - r0;
      if (delta !== 1) {
        throw new Error('render-coalesce: a 30-push burst in one frame produced '
          + delta + ' renders, expected exactly 1 (rAF coalescing)');
      }
      if (len !== burstFrom + 30) {
        throw new Error('render-coalesce: model holds ' + len
          + ' events, expected ' + (burstFrom + 30) + ' (burst events lost)');
      }
      return `30 pushes in one frame -> ${delta} render; model grew ${burstFrom} -> ${len}`;
    });

    // L4 — chat pill: a message arrives while the reader is scrolled up
    // in a DEEP-LINKED channel. The channel's real history (30 rows) was
    // appended at driver start (before ANY page opened — a residual
    // chat-change racing the chat page's boot would race its own render,
    // and the atBottom decision is a 16px threshold the one-line fixture
    // channel has no room to satisfy).
    const chatFile = path.join(COMPANY, 'chat', 'engineering.md');

    await leg('chat-pill', async () => {
      await nav('chat', BASE, '#/chat/engineering');
      await waitFor('the chat transcript to be scrollable', async () => {
        const p = await cdp.eval(
          "(function(){var m=document.getElementById('chat-msgs');return m?[m.scrollHeight-m.clientHeight,null]:[0,null]})()");
        return Array.isArray(p) && p[0] > 16 ? p[0] : null;
      });
      // Settle: the header's message count must be STABLE (two polls)
      // before the leg measures — a concurrent re-render in flight would
      // otherwise reset the reader's position after the scroll below.
      let last = null, stable = 0;
      while (stable < 2) {
        const c = await cdp.eval(
          "(function(){var h=document.querySelector('#chat-view .chat-header');return h?h.textContent:null})()");
        if (c === last) stable++; else { stable = 0; last = c; }
        await sleep(300);
      }
      // Scrolled-up reader: pin scrollTop to 0 (re-pin if a late render
      // replaces the element and resets it to the tail).
      for (let i = 0; i < 5; i++) {
        await cdp.eval("(function(){var m=document.getElementById('chat-msgs');if(m)m.scrollTop=0;return true})()");
        await sleep(300);
        const st = await cdp.eval(
          "(function(){var m=document.getElementById('chat-msgs');return m?m.scrollTop:null})()");
        if (st === 0) break;
      }
      fs.appendFileSync(chatFile,
        '\n---\n\n**[2026-11-04T12:00:00Z] ic-engineer-cdp**\nThe message the leg is waiting for — it arrived while you were reading history.\n');
      const pill = await waitFor('the \'N new — jump to latest\' pill', async () => {
        const t = await cdp.eval(
          "(function(){var p=document.getElementById('chat-new-pill');return p?p.textContent:null})()");
        return (t && t.indexOf('new') !== -1) ? t : null;
      });
      return `pill read '${pill.trim()}' after the scrolled-up append`;
    });

    // L6 — log deep link: the deep-linked log viewer receives a live
    // append (the refresh path is a deep link — a stale viewer would
    // render once and never see the line).
    const logFile = path.join(COMPANY, 'logs', 'llm-usage.log');
    const logLines = fs.readFileSync(logFile, 'utf8').split('\n').filter(Boolean);
    const lastLine = logLines[logLines.length - 1];
    const marker = 'cdp-leg-marker-' + Date.now();

    await leg('log-deep-link', async () => {
      // T5 (0.22): bounded in-leg retry on the TRANSIENT signature — on
      // the loaded runner box the deep-linked /api/logs fetch left the
      // pane stuck on 'Loading logs...' in two of the first three CI
      // draws (the same leg passes every local draw). A FRESH document
      // per attempt (an about:blank round-trip: attempt 2 starts from
      // the state attempt 1 did, not its wreckage) and a per-attempt
      // marker keeps the live-append claim honest. A deterministic SPA
      // defect fails BOTH attempts, and the message names the state.
      pageErrors.length = 0;
      let first = null;
      // T5: the failure signature ('Loading logs...', no #log-content)
      // is indistinguishable between a hung /api/logs fetch and a
      // boot-time exception — this names which. The resource entries
      // prove whether the SPA's fetch ever COMPLETED; the parallel
      // page-context fetch proves the route itself is open.
      const diag = async () => {
        try {
          const s = await cdp.eval(
            "(function(){var e=performance.getEntriesByType('resource').filter(function(x){return x.name.indexOf('/api/logs')!==-1}).map(function(x){return Math.round(x.duration)+'ms/'+(x.encodedBodySize||0)+'B'}).join(',')||'no /api/logs entry (the SPA fetch never completed)';return 'readyState='+document.readyState+' | /api/logs: '+e+' | diag-fetch: '+(window.__diagOutcome||'not scheduled')})()");
          const errs = pageErrors.length ? ' | page exceptions: ' + pageErrors.join(' ;; ').slice(0, 400) : ' | page exceptions: none';
          return s + errs;
        } catch { return 'diag eval failed'; }
      };
      for (let n = 1; n <= 2; n++) {
        try {
          if (n === 2) {
            await cdp.send('Page.navigate', { url: 'about:blank' });
            await waitFor('the about:blank attempt reset', async () => {
              const h = await cdp.eval('location.href');
              return (h === 'about:blank') ? true : null;
            }, 10000);
          }
          await nav('logs', BASE, '#/logs/llm-usage.log');
          // Wait for the SPA to be UP first (checkStatus resolved — the
          // nav bar flips from the markup's display:none to flex). A
          // slow runner tab can stretch the page LOAD past 25s; the
          // content window below then measures the deep-link render
          // itself, not the load.
          await waitFor('the SPA to connect (nav bar visible)', async () => {
            const d = await cdp.eval(
              "(function(){var el=document.getElementById('nav');return el?el.style.display:null})()");
            return (d && d !== 'none') ? true : null;
          }, 30000);
          // T5: schedule the parallel diagnostic fetch (the same
          // read-only URL the SPA is fetching; a 3s abort keeps it
          // honest — if it completes while the SPA's did not, the SPA
          // is at fault, not the route).
          try {
            await cdp.eval(
              "window.__diagOutcome='pending';(async()=>{try{var ctl=new AbortController();var t=setTimeout(function(){ctl.abort()},3000);var r=await fetch('/api/logs',{signal:ctl.signal,cache:'no-store'});clearTimeout(t);var j=await r.json();window.__diagOutcome='OK '+r.status+' ('+(Array.isArray(j)?j.length+' entries':'weird shape')+')'}catch(err){window.__diagOutcome='FAILED '+(err.name||'')+' '+(err.message||'')}})()");
          } catch {}
          await waitFor('the deep-linked log viewer to render its content', async () => {
            const c = await cdp.eval(
              "(function(){var el=document.getElementById('log-content');return el?el.textContent:null})()");
            return (c && c.indexOf(lastLine) !== -1) ? true : null;
          });
          const m = marker + (n === 2 ? '-r2' : '');
          fs.appendFileSync(logFile, m + '\n');
          await waitFor('the appended line to reach the live viewer', async () => {
            const c = await cdp.eval(
              "(function(){var el=document.getElementById('log-content');return el?el.textContent:null})()");
            return (c && c.indexOf(m) !== -1) ? true : null;
          });
          return 'the live append landed in the deep-linked viewer' +
            (n === 2 ? ' (fresh document, attempt 2)' : '');
        } catch (e) {
          first = first || (e.message || String(e));
          if (n === 2) {
            // T5: a FRESH driver-side connection (no Chrome in the loop)
            // at the exact moment of failure — instant means the server
            // is fine and the browser's pool is stuck; a hang means the
            // server's loop is blocked.
            const t0 = Date.now();
            let direct = 'direct fetch errored';
            try {
              const r = await fetch(BASE + '/api/logs');
              await r.json();
              direct = 'OK ' + r.status + ' in ' + (Date.now() - t0) + 'ms';
            } catch (e) {
              direct = 'FAILED after ' + (Date.now() - t0) + 'ms: ' +
                (e.name || '') + ' ' + (e.message || '');
            }
            throw new Error('log-deep-link: both attempts failed — ' + first +
              ' | diag: ' + await diag() + ' | driver-direct: ' + direct);
          }
        }
      }
    });

    // L9 — rounds-drill: the deep-linked rounds detail renders its
    // entries, survives a reload (the rehydration contract on the
    // rounds face), and the face's back button returns to the list.
    await leg('rounds-drill', async () => {
      await nav('rounds', BASE, '#/rounds/round-009');
      await waitFor('the deep-linked round detail to render', async () => {
        const c = await content();
        return (c && c.indexOf('round-009') !== -1 && c.indexOf('agent-0') !== -1)
          ? c.slice(0, 160) : null;
      });
      // Rehydration: a reload at the same hash stays in the detail
      // (T4's contract, on the rounds face).
      await cdp.send('Page.reload');
      await waitFor('the reloaded page to rehydrate the detail', async () => {
        const h = await cdp.eval('location.hash');
        if (h !== '#/rounds/round-009') return null;
        const c = await content();
        return (c && c.indexOf('agent-0') !== -1) ? c.slice(0, 160) : null;
      });
      // Back navigation: the face's button returns to the list.
      await cdp.eval(
        "(function(){var b=[].slice.call(document.querySelectorAll('button')).filter(function(x){return x.textContent.indexOf('Back to rounds')!==-1})[0];if(!b)throw new Error('no Back button in the detail');b.click();return 1})()");
      await waitFor('the back button to land on the rounds list', async () => {
        const h = await cdp.eval('location.hash');
        return (h === '#/rounds') ? h : null;
      });
      return 'detail → reload → back: the rounds face keeps its place';
    });

    // L10 — ticket-pipeline: S3's face in a browser. The seeded
    // IT-0002 ticket opens its modal (card click — the operator
    // path; a direct showTicket call is the documented fallback if
    // the board renders no card) and the Pipeline section shows the
    // journey: rows with round chips and the attempts summary.
    await leg('ticket-pipeline', async () => {
      await nav('pipeline', BASE, '#/board/it');
      await waitFor('the seeded ticket card to render', async () => {
        const c = await content();
        return (c && c.indexOf('IT-0002') !== -1) ? 'card present' : null;
      });
      const viaCard = await cdp.eval(
        "(function(){var c=[].slice.call(document.querySelectorAll('.ticket-card')).filter(function(x){return x.textContent.indexOf('IT-0002')!==-1})[0];if(c){c.click();return 'card'}return null})()");
      if (!viaCard) await cdp.eval("showTicket('it','IT-0002')");
      await waitFor('the pipeline rows to render in the modal', async () => {
        const t = await cdp.eval(
          "(function(){var el=document.getElementById('ticket-pipeline');return el?el.textContent:null})()");
        if (!t) return null;
        return (t.indexOf('10 attempts') !== -1 && t.indexOf('round-008') !== -1
          && t.indexOf('round-010') !== -1) ? t.slice(0, 200) : null;
      });
      return (viaCard ? 'modal via card click' : 'modal via showTicket') +
        ': 10 attempts across rounds 008/009/010';
    });

    // L11 — log-large-window: S1's log face at scale. The 250-line
    // synthetic log deep-linked shows the LAST 200 lines under the
    // TRUE total: line 250 present, line 51 present at the window
    // boundary, line 50 absent, and the header names "250 total
    // lines (showing last 200)". The window is asserted in ONE eval
    // after the viewer renders, so a wrong window fails with the
    // named boundary, not a timeout.
    await leg('log-large-window', async () => {
      await nav('biglog', BASE, '#/logs/big-face.log');
      await waitFor('the big log viewer to render', async () => {
        const t = await cdp.eval(
          "(function(){var el=document.getElementById('log-view');return el?el.textContent:null})()");
        return t ? 'rendered' : null;
      });
      const check = await cdp.eval(
        "(function(){var el=document.getElementById('log-view');var t=el?el.textContent:'';var bad=[];" +
        "if(t.indexOf('BIGFACE-LINE-250')===-1)bad.push('last line 250 MISSING');" +
        "if(t.indexOf('BIGFACE-LINE-051')===-1)bad.push('window start line 51 MISSING');" +
        "if(t.indexOf('BIGFACE-LINE-050')!==-1)bad.push('line 50 LEAKED into the window');" +
        "if(t.indexOf('250 total lines (showing last 200)')===-1)bad.push('true total NOT named');" +
        "return bad.length?('WINDOW WRONG: '+bad.join('; ')):'ok';})()");
      if (check !== 'ok') throw new Error('log-large-window: ' + check);
      return '250-line log: last 200 shown, true total named';
    });
  } finally {
    if (cdp) cdp.close();
    try { chrome.child.kill('SIGKILL'); } catch {}
    try { fs.rmSync(chrome.profile, { recursive: true, force: true }); } catch {}
  }

  const failed = results.filter((r) => !r.ok);
  console.log('──────────────────────────────────────────────────');
  console.log((failed.length
    ? 'CDP LEGS: ' + failed.length + '/' + results.length + ' FAILED'
    : 'CDP LEGS: all ' + results.length + ' passed') + '  (chrome: ' + CHROME + ')');
  process.exit(failed.length ? 1 : 0);
}

main().catch((e) => {
  console.error('CDP legs crashed: ' + (e && e.stack || e));
  process.exit(1);
});
