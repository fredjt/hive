#!/usr/bin/env node
// ---------------------------------------------------------------------------
// S1 (0.24): bounded-read driver — zero-dependency (bare node, no npm
// packages), run from tests/test_dashboard.py like the other drivers.
//
// Exercises the shared incremental reader and the windowed log tail in
// lib/dashboard/sse.js against the pre-0.24 whole-file implementations:
//
//   1. BOUNDNESS: N appends to an F-byte stream file cost ≈ F + N×(delta
//      + 64B head fingerprint) cumulative bytes read — NOT (N+1)×F.
//   2. PARITY: incremental reads return exactly the lines the old
//      full-file reader (readFileSync → split('\n') → filter(Boolean))
//      would, for newline-terminated files.
//   3. TRUNCATION: log-rotate's in-place contract (same inode, size
//      shrinks) resets the cache — no stale lines, no crash; truncate-
//      and-regrow past the old size is caught by the head fingerprint.
//   4. REPLACEMENT: a new inode at the same path resets the cache.
//   5. PARTIAL HOLD-BACK: an unterminated trailing line is NOT served
//      until its newline lands — then served exactly once, whole.
//   6. LOG-TAIL GOLDEN: readLogTail(file, 200) is deep-equal to the
//      true-tail computation (split('\n') → drop the trailing-newline
//      phantom → slice(-200) → join('\n'), totalLines = real line
//      count; S4 0.24) on empty, small, no-trailing-newline, and a
//      2000-line log LARGER than the 512 KB window (forces the
//      mid-line window start + doubling path).
//
// Exit code 0 = all green; 1 = any failure. Each check prints ok/FAIL.
// ---------------------------------------------------------------------------
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const assert = require('assert');
const sse = require(path.join(__dirname, '..', 'lib', 'dashboard', 'sse.js'));

let failures = 0;
function check(name, fn) {
  try { fn(); console.log('ok   - ' + name); }
  catch (e) { failures++; console.error('FAIL - ' + name + '\n  ' + (e && e.message)); }
}

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'sse-delta-'));
const jsonl = (i) =>
  JSON.stringify({ type: 'assistant', i, pad: 'x'.repeat(120) }) + '\n';

// The OLD implementations, verbatim — the golden reference.
function oldReadLines(file) {
  let lines = [];
  try { lines = fs.readFileSync(file, 'utf8').split('\n').filter(Boolean); } catch {}
  return lines;
}
function oldLogTail(file, maxLines) {
  const content = fs.readFileSync(file, 'utf8');
  const lines = content.split('\n');
  // S4 (0.24): the golden counts REAL lines — a trailing newline
  // terminates the last line and adds no phantom empty one (the
  // pre-0.24 len(split) called a 250-line log 251, and an empty file
  // 1 line).
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  return { content: lines.slice(-maxLines).join('\n'), totalLines: lines.length };
}

try {
  // 1+2. bounded delta reads + parity on a ~5 MB appending file -----------
  check('delta reads are bounded and line-identical to the full reader', () => {
    const f = path.join(tmp, 'big.jsonl');
    let text = '';
    for (let i = 0; i < 30000; i++) text += jsonl(i);        // ≈ 5 MB
    fs.writeFileSync(f, text);
    sse.resetReadStats();
    let r = sse.readStreamLinesBounded(f);
    assert.ok(r && r.lines.length === 30000, 'initial read: 30000 lines');
    assert.deepStrictEqual(r.lines, oldReadLines(f), 'initial parity');
    const APPENDS = 20, PER = 50;
    let added = 0;
    for (let k = 0; k < APPENDS; k++) {
      let chunk = '';
      for (let i = 0; i < PER; i++) chunk += jsonl(30000 + k * PER + i);
      fs.appendFileSync(f, chunk);
      added += Buffer.byteLength(chunk);
      r = sse.readStreamLinesBounded(f);
      assert.ok(r.lines.length === 30000 + (k + 1) * PER, 'append ' + k + ' served');
    }
    assert.deepStrictEqual(r.lines, oldReadLines(f), 'final parity');
    const st = sse.readStats();
    // Bound: one full read + per-append (delta + 64B head), + slack.
    const budget = Buffer.byteLength(text) + added + APPENDS * (64 + 512) + 4096;
    assert.ok(st.bytesRead <= budget,
      'bytesRead ' + st.bytesRead + ' exceeds budget ' + budget);
    // The point of S1: NOT (N+1)× the file size.
    assert.ok(st.bytesRead < Buffer.byteLength(text) * 1.5 + added,
      'bytesRead ' + st.bytesRead + ' suggests whole-file re-reads');
  });

  // 3. truncation resets (log-rotate's in-place contract) ------------------
  check('in-place truncation (same inode) resets the cache', () => {
    const f = path.join(tmp, 'trunc.jsonl');
    fs.writeFileSync(f, 'a\nb\nc\n');
    const ino = fs.statSync(f).ino;
    let r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['a', 'b', 'c']);
    const fd = fs.openSync(f, 'r+');
    fs.ftruncateSync(fd, 0);
    fs.writeSync(fd, 'x\n');
    fs.closeSync(fd);
    assert.strictEqual(fs.statSync(f).ino, ino, 'inode preserved (rotate contract)');
    r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['x'], 'no stale lines after truncate');
  });

  check('truncate-and-regrow past the old size resets via head fingerprint', () => {
    const f = path.join(tmp, 'regrow.jsonl');
    fs.writeFileSync(f, 'a\nb\nc\n');                          // 6 bytes
    let r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['a', 'b', 'c']);
    const fd = fs.openSync(f, 'r+');
    fs.ftruncateSync(fd, 0);
    fs.writeSync(fd, 'x\ny\nz\nw\n');                          // 8 bytes > 6
    fs.closeSync(fd);
    r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['x', 'y', 'z', 'w'], 'regrow caught');
  });

  // 4. replacement (new inode) resets ---------------------------------------
  check('file replacement (new inode) resets the cache', () => {
    const f = path.join(tmp, 'repl.jsonl');
    fs.writeFileSync(f, 'old\n');
    let r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['old']);
    fs.unlinkSync(f);
    fs.writeFileSync(f, 'new1\nnew2\n');                       // fresh inode
    r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, ['new1', 'new2']);
  });

  // 5. partial-line hold-back ------------------------------------------------
  check('unterminated trailing line is held back, then served once', () => {
    const f = path.join(tmp, 'partial.jsonl');
    // The first line is > 64 bytes so the head fingerprint is stable
    // across the append — the DELTA path (not a full re-read) must do
    // the hold-back merge.
    const p1 = 'p1-' + 'x'.repeat(100) + '\n';
    fs.writeFileSync(f, p1 + 'p2');                             // p2 unterminated
    let r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines, [p1.slice(0, -1)], 'partial held back');
    fs.appendFileSync(f, ' continued\np3\n');
    r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines,
      [p1.slice(0, -1), 'p2 continued', 'p3'], 'served whole, once');
    r = sse.readStreamLinesBounded(f);
    assert.deepStrictEqual(r.lines,
      [p1.slice(0, -1), 'p2 continued', 'p3'], 'no duplicate on re-read');
  });

  // 6. readLogTail golden vs the old whole-file computation ------------------
  check('readLogTail is golden-identical to the true-tail computation', () => {
    const fe = path.join(tmp, 'empty.log');
    fs.writeFileSync(fe, '');
    const fsmall = path.join(tmp, 'small.log');
    fs.writeFileSync(fsmall, 'hello\nworld\n');
    const fnl = path.join(tmp, 'nonl.log');
    fs.writeFileSync(fnl, 'a\nb\nccc');                        // no trailing newline
    const fbig = path.join(tmp, 'big2000.log');
    let big = '';
    for (let i = 0; i < 2000; i++) {
      big += '[2026-12-11T00:00:00Z] line ' + String(i).padStart(4, '0') + ' ' + 'y'.repeat(360) + '\n';
    }
    fs.writeFileSync(fbig, big);
    assert.ok(Buffer.byteLength(big) > 512 * 1024, 'big log exceeds the window');
    for (const f of [fe, fsmall, fnl, fbig]) {
      assert.deepStrictEqual(sse.readLogTail(f, 200), oldLogTail(f, 200),
        'golden mismatch on ' + path.basename(f));
    }
    // append after a read → the (ino, size) memo invalidates by size
    fs.appendFileSync(fbig, 'appended line\n');
    assert.deepStrictEqual(sse.readLogTail(fbig, 200), oldLogTail(fbig, 200),
      'golden after append');
  });

  // missing file → null (handlers map it to their not-found envelope) -------
  check('missing files map to null, not a throw', () => {
    assert.strictEqual(sse.readStreamLinesBounded(path.join(tmp, 'nope.jsonl')), null);
    assert.strictEqual(sse.readLogTail(path.join(tmp, 'nope.log'), 200), null);
  });
} finally {
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
}

if (failures) { console.error(failures + ' check(s) FAILED'); process.exit(1); }
console.log('all sse-delta checks passed');
process.exit(0);
