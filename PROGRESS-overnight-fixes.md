# Overnight-run fixes — progress (2026-12-12)

## Committed (verified green in targeted runs)
- F1 harness verdict: blocked commands no longer fail a completed run
  (lib/core/agent-harness.py; tests/test_harness_verdict.py NEW, 7 tests).
  is_error = nonzero exit OR flagged .company mutation OR max-turns.
  subtype: final | sandbox-violation | max-turns | agent-exit-error | llm-unavailable.
  Exit code line simplified (result dict never had "ok").
- F2 install write protection: policy blocks write targets under
  HIVE_INSTALL_DIR/HIVE_ROOT (with working-tree carve-out when the install
  root CONTAINS the cwd — dev-repo/test case only; field = disjoint = total
  protection); backstop snapshots install/lib per command (install_mutated,
  __pycache__ excluded); install mutations count as sandbox violations.
  Quoted redirect targets (single+double quotes) now captured (space-in-path
  hardening). tests/test_install_protection.py NEW (13 tests).
  tests/test_sandbox_enforcement.py: e2e contract updated to F1 semantics +
  company fixture pins HIVE_INSTALL_DIR; conftest autouse leak documented.
  tests/test_xdist_contract.py: PINNED_SITES + mkdtemp message format bug.

## Committed (tests written, targeted + touched-file runs green)
- F3 rounds archive (52321b1): round_archive -> history/<round_id>.json
  + /rounds/:rid content-scan fallback. Tests: TestRoundArchiveNaming
  (4), TestRoundDetailLegacyArchive (4).
- F8 vp-review round entries (7cf6b54): round_entry running/done around
  the vp-review spawn. Test: test_vp_review_entries_join_the_round_log.
- F9 resume planning stages (e6054c5): START_STAGE case — vp-plan /
  ceo-bugfix-plan / vp-bugfix-plan re-run the missing planning. Tests:
  test_relance_at_vp_plan_replans_not_skips, test_relance_at_bugfix_plans_replans.
- spawn-env env-dump path fix (0e34aac): F2 protection follow-up.
- Touched-file run: test_state_layer + test_sprint_lifecycle +
  test_dashboard = 252 passed, 5 skipped.

## Committed (continued)
- F4 reports panel (fac53ec): /api/reports scans .company/reports/**
  (sprint-reviews typed, generic recursive pass, seen-set dedup).
  Tests: TestReportsPanelApi (3). Fixture regen: f5e3bc1.
- F5 nav highlight (ba79831): every panel lights its OWN button by
  label (setActiveNavByLabel); openRound deep-link path too. Tests:
  TestNavHighlightWiring (2).
- Full suite: 2 failed/1727 passed — both triaged: spa_fixture_drift
  (F4 fixture, regenerated f5e3bc1, green); llm_outage_halt recover
  test passes in isolation (load flake, 60s planning wait under 22
  workers).

- F7 config panel (0956681): showConfig keeps the handler's nulls
  (doc/lt = ...||null instead of ||{}); doctor and llm-test each render an
  explicit "never run" state naming the next step. The red FAIL over "all
  checks passed" contradiction and the dead-code llm-test branch ({} is
  truthy) are gone; real PASS/FAIL verdicts unchanged. Tests:
  TestConfigPanelNeverRun (4) — node harness runs the REAL showConfig
  against stubbed globals for never-run/passing/failing payloads, plus the
  handler's null contract on a bare company.
- F6 activity reset (faa46d9): ROOT CAUSE FOUND statically —
  renderSpawnStream/renderGlobalStream were the ONLY #content writers with
  no activeView gate. Stream state (activityStream.spawnId / globalStream.open)
  persists across navigation by design, so once a stream was opened, every
  spawn-stream-event push, SSE reconnect catch-up, and gap resync repainted
  the stream over whatever panel was active — exactly "resets to the
  activity panel when new activity came in". Fix: gate the PAINT on
  activeView==='activity' in both renderers; buffers keep filling (handlers
  append before scheduling), refreshActivity re-renders on return, so the
  persistence behavior is unchanged. Tests: TestStreamRenderPaintGateStatic
  (gate precedes first #content write) + TestStreamRenderPaintGate (node
  harness, real renderers, stubbed DOM: 0 paints off-view, 2 on-view).
  Full dashboard file after both fixes: 204 passed, 5 skipped.

- F10 breaker now counts doer-stage LLM outages: llm_outage_note_failure
  wired into ALL six remaining spawn failure paths (tdd-red, tdd-green,
  verify, deliverable-doer, verify-deliverable, vp-review) — the overnight
  run's outage hit the doer stages and the plan/release-verify-only counter
  never tripped, so tickets bounced/iterated against a dead endpoint instead
  of the runner halting with an incident. note_failure's last-line
  llm-unavailable check is unchanged, so generic failures still never count.
  Tests: TestDoerStageOutageWiring (2, static wiring guard: every
  agent-spawn.sh site reports to the breaker + each doer stage named).

- F11 NO-TESTS verdict (448396f): ported the IT-0004 field edit into the
  repo's release-test-suite.sh — a framework-less project now exits 4
  with a NO-TESTS verdict BEFORE the release-metadata block (no
  tarball/sha256 stamped for a build that never ran); sprint-lifecycle
  captures the exit code and logs NO-TESTS distinctly from FAIL (same
  retry path). Tests: new exit-4 guard; the two existing
  release-test-suite fixtures gained a detected, PASSING framework
  (pytest.ini + smoke test); version test regained its with-VERSION case.
- F12 ticket_create leniency: labels/acceptance_criteria accept the
  string shapes agents actually send — JSON-encoded lists and
  newline/comma-separated strings normalize via _coerce_str_list before
  args are built (a raw string hitting the joins would have joined
  CHARACTERS). Schema widened to list[str] | str | None. The overnight
  agent burned two turns on "Input should be a valid list".
  Tests: TestTicketCreateListLeniency (5); test_mcp_tools.py 51 passed.

## Known open items (not started)
- (overnight fix queue F1..F12: COMPLETE — all committed and pushed;
  plus verification follow-ups 2f8fc61, 5f694e1)
- (RESOLVED) Full-suite re-run after 2d02c35..81a1fb8 first showed
  21 failures: 20 lifecycle + the outage-halt recovery test. Bisect
  (sprint-lifecycle.sh vs release-test-suite.sh across F10/F11)
  pinned F11's NO-TESTS exit-4: the LifecycleHarness fixture projects
  carried no test framework, so build-and-test correctly refused PASS,
  burned the release-retry cap, and the sprint never archived.
  Fixed in 2f8fc61 — every harness project now gets pytest.ini + a
  passing smoke test at setup. The 1 remaining failure was a load
  flake (60s recovery-planning wait budget exceeded under 22-worker
  contention; all earlier asserts passed) — widened to 180s in 5f694e1.
  FINAL full-suite re-run: 1748 passed, 6 skipped, 0 failed (312.87s).

## G queue (second evaluation pass of the fresh remote run) — COMPLETE

All four committed and pushed, each with a regression test:

- G1  3171343 fix(harness): mid-loop LLM outage ends the run as a
      failure — is_error / exit 1 / subtype "llm-unavailable" (the
      verdict the F10 breaker keys on), never subtype "final" over
      partial work. (Overnight: vp-it's run died mid-round and still
      reported success.)
- G2  1617929 fix(harness): mcp-arg parsing is quote/bracket-aware
      (description="a, b" stays one value); unparsable blocks append an
      mcp-parse-failed sentinel — parse-warning event + fed-back
      correction instead of a silently truncated tool call. (Overnight:
      FINANCE's XML-in-fence calls vanished.)
- G3  90c29b7 fix(harness): near-miss markup alongside real actions
      emits parse-warning (dropped-markup-in-mixed-turn) and tells the
      model the dropped calls did NOT execute. (Overnight: vp-it planned
      on XML calls that never ran.)
- G4  b64085d fix(runner): pick_next_ticket priority-2 reclaims ANY
      in-progress ticket (runner is serial — in-progress at pick time is
      always stale state); engineer-crash bounces now increment
      bounce_count and hit the cap with reason "engineer-crash".
      (Overnight: a halted ticket and an engineer-failure bounce both
      stranded in in-progress with bc=0 while the sprint advanced.)

Verification: targeted files green (53 parse/feedback, 8 verdict,
38 lifecycle/outage/e2e incl. the 3 new G4 tests). Full-suite re-run
after G4: 1757 passed, 6 skipped, 0 failed (362.17s) —
  +9 tests vs the 1748 F-series baseline, exactly the G-queue additions.

## Remaining / next

- Nothing open from the evaluation passes. Optional: redeploy the
  fixed install to fredt@192.168.1.6 and re-run a fresh company to
  confirm the field fixes end-to-end.

## H-series (2026-12-13, fresh-company field run on hive-test)

Field run: fresh company ("Build a YouTube downloader"), install byte-identical
to HEAD at start. Monitoring + headless-dashboard verification (ssh tunnel
3456 + chromium CDP screenshots, dashshots/cdp-*.png) surfaced:

- **H1** `3aa97a7` — FALSE sandbox-violation verdicts. The runner appends each
  spawn's stdout to a per-agent log (.company/logs/ceo.log etc.); that append
  lands in the same async window as the stream tee and, for a fast bash block,
  fell between the harness's before/after .company snapshots and was blamed on
  the agent's command. The CEO's read-only `cat` judged sandbox-violation →
  exit 1 → "CEO plan failed" although the direction file was written, stamped,
  and used by every VP. Fix: runner exports HIVE_AGENT_LOG; the harness excludes
  it from the mutation diff exactly like HIVE_STREAM_FILE (path-exact — an
  unrelated concurrent write is still flagged). 3 regression tests.
- **H2** `56e598c` — the runner's EC!=0 branch claimed "continuing without
  direction" even when the direction file existed and was complete. Now the log
  states the truth (exit code stands in the round entry; direction file complete
  → VPs plan from it). Regression test via new stub mode ceo-fail-with-direction.
- **H3** `10ab956` — dashboard: esc() did String(s||''), so every zero count
  rendered as a BLANK tile (Sprint dashboard Done/Backlog tiles showed labels
  with no number). Fixed esc() and the closure-local escHtml(); spa_smoke gains
  a zero-escape check + an empty-.num invariant in every fixture.

Dashboard verification results (screenshots): nav highlight lands on the ACTIVE
panel (old off-by-one gone); Config shows Doctor PASS (37 checks) + LLM test OK
(old "everything failing" gone — doctor/llm-test now run at creation); Rounds
panel lists live entries with honest statuses; Reports "0 total" is CORRECT
(.company/reports is empty this early); Sprint/Tickets/Logs/Activity/Roster/Board
render with live data.

Full suite after H-series: 1762 passed, 6 skipped, 0 failed (313.88s).

NOTE: the hive-test install predates H1-H3; they take effect on the laptop only
after a redeploy (do not hot-swap lib/ while the company is running — bash reads
scripts incrementally).

## CI-red diagnosis + fix (2026-12-14/15, runs #376–#378 + scheduled)

Every push from `harness: allow rm-family commands … /tmp scratch`
(c89c4d8) on was red — all three Tests legs AND the scheduled
reproducibility row, each with EXACTLY one failure:
`test_sandbox_enforcement.py::TestSnapshotBackstop::test_deletion_is_flagged`
(`assert not res["ok"]` → True; 1841 passed each leg).

Root cause: CI runners set TMPDIR=/tmp, so the `company` fixture
(pytest tmp_path) lives under /tmp — and c89c4d8's rm-/tmp allowance
made `rm <company>/roster.json` policy-legal there. Local boxes put
pytest tmp under unsloth-tmp/ (TMPDIR override), so every local run was
green: an environment-dependent HOLE IN THE ALLOWANCE, not a test bug.
On any machine where a project lives under /tmp, the allowance would
let an agent rm .company live state — a G4-boundary regression in
production, caught only by CI's different TMPDIR.

Fix (1b98fed): `_segment_is_rm_tmp` now realpath-resolves every path
argument and requires it strictly under the system /tmp AND outside
$COMPANY_DIR. Resolution also closes two pre-existing lexical-prefix
holes: `rm -rf /tmp/` (trailing slash) and cwd-relative `..` escapes.
Tests: two new regression tests (company-under-literal-/tmp exclusion,
dotdot/bare-root escapes; both verified red pre-fix via stash, green
post-fix); PINNED_SITES extended with the mkdtemp(dir="/tmp") reason
(the snowball guard demands a documented extension). The CI-red test
itself is UNCHANGED — reproduced red under TMPDIR=/tmp pre-fix, green
post-fix. b01265a refreshes the stale "xdist #1402 unmerged" pin
rationale (3.9.0 shipped it 2026-12-11; the pytest<9.2 cap stands
until 9.2+xdist>=3.9 are verified green together).

Red herrings ruled out on the way: pytest-xdist 3.9.0 (fresh-install
drift — the -n 4 subset with 3.9.0 is 65/65 green; CI legs passed
1841 tests under it), and test_full_round_e2e's 150s-wall failure in
LOCAL full-suite runs (co-tenant llama-server + adaptive workers;
passes solo in 59s, passes all CI legs; its flow issues no rm).

Remote (192.168.1.6): fixed harness deployed to
~/.local/share/hive/lib/core/agent-harness.py (company stopped;
py_compile OK; byte-identical to local).
