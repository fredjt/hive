"""Behavioral tests for sprint-lifecycle.sh with agent-spawn stubbed.

The real driver spawns LLM agents through lib/core/agent-spawn.sh. These
tests run the REAL sprint-lifecycle.sh against a temporary project, with a
temporary copy of lib/ in which core/agent-spawn.sh is replaced by a
recording stub (logs env + prompt per spawn and, per STUB_MODE, may call
ticket-approve.sh or fail on the verify stage). Everything else
ticket-move, sprint-fill, verification-gates, ticket-approve, git, the
release test suite) runs for real.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


INSTALL_DIR = Path(__file__).resolve().parent.parent
LIFECYCLE = INSTALL_DIR / "lib" / "tools" / "sprint-lifecycle.sh"

DEPT = "backend"          # dynamic (non-admin) dept -> full code gates
TICKET = "TICK-1"
TITLE = "ALPHATITLE distinctive title marker"
DESC = "ALPHADESC distinctive description marker"

# T2 (0.13): the lib/ copy is hardlinked, not byte-copied.
#
# The session-scoped _t2_lib_base fixture hardlinks the repo's lib/ ONCE
# per worker (read-only shared pages); each test's hive copy then
# hardlinks FROM the base, and the small WRITE_TARGET_DENYLIST of files
# the test rewrites IN PLACE is copied as real files — a write can never
# write through a shared inode into the base (or, via the base, the repo
# itself). Everything else is read-only, so sharing pages across tests
# and workers is safe; the per-test destination stays per-test (the xdist
# worker contract is untouched).
#
# WRITE_TARGET_DENYLIST: every path the test module touches under the
# per-test lib copy must appear here (TestHardlinkBaseContract scans the
# module source and fails on any new one — a new in-place write target
# must join the denylist or the guard fails). Paths are relative to the
# copy root (the dir that contains lib/).
WRITE_TARGET_DENYLIST = (
    "lib/core/agent-spawn.sh",
)

_T2_LIB_BASE = None  # set by the session fixture, below


def _t2_hl_copy(src, dst):
    """copy_function for the session base: hardlink when the filesystem
    allows, plain byte copy otherwise (cross-device)."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


@pytest.fixture(scope="session", autouse=True)
def _t2_lib_base(tmp_path_factory):
    """The hardlink base of lib/ (T2, 0.13): built ONCE per session
    (per xdist worker). __pycache__ is excluded — a hardlinked .pyc that
    python rewrites on import would write through the shared inode into
    the base and the repo; a fresh pycache is created in the copy
    instead."""
    global _T2_LIB_BASE
    if _T2_LIB_BASE is None:
        base = tmp_path_factory.mktemp("t2-lib-base") / "lib"
        shutil.copytree(
            INSTALL_DIR / "lib", base,
            copy_function=_t2_hl_copy,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _T2_LIB_BASE = base
    return _T2_LIB_BASE


def _t2_copy_lib(base_lib, dest):
    """Per-test lib/: hardlinks from the session base; the
    WRITE_TARGET_DENYLIST entries are real copies (the test rewrites them
    IN PLACE — a write through a hardlink would corrupt the shared base
    and, via the base, the repo's own file)."""
    # Denylist paths are relative to the COPY ROOT (the dir containing
    # lib/) — base_lib IS the lib dir, so rel() from its PARENT.
    root = os.path.dirname(os.path.abspath(base_lib))
    def _c(src, dst):
        rel = os.path.relpath(src, root)
        if rel in WRITE_TARGET_DENYLIST:
            shutil.copy2(src, dst)
        else:
            _t2_hl_copy(src, dst)
    shutil.copytree(
        base_lib, dest, copy_function=_c,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

STUB_AGENT_SPAWN = r'''#!/usr/bin/env bash
# Test stub for agent-spawn.sh: records each spawn (env + prompt + the
# sprint stage at that moment) and optionally acts on the verify stage.
log() { printf '%s\n' "$@" >> "$AGENT_SPAWN_LOG"; }
args=("$@")
[ "${args[0]:-}" = "--" ] && args=("${args[@]:1}")
PROMPT="${args[*]}"
log "=== SPAWN agent=$HIVE_AGENT dept=$HIVE_DEPT ticket=$HIVE_TICKET stage=$(jq -r '.stage // "?"' "$COMPANY_DIR/sprints/current.json" 2>/dev/null)"
printf '%s\n' "$PROMPT" >> "$AGENT_SPAWN_LOG"
log "=== END SPAWN agent=$HIVE_AGENT ==="
case "${STUB_MODE:-noop}" in
  approve)
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: verify"; then
      bash "$SKILL_DIR/lib/tools/ticket-approve.sh" "$HIVE_DEPT" "$HIVE_TICKET" \
        "stub-verifier" "Stub approval: checked the diff against every acceptance criterion, re-ran the suite green, and probed the edge cases called out in the ticket." \
        >> "$AGENT_SPAWN_LOG" 2>&1
    fi
    ;;
  fail-verify)
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: verify"; then
      log "STUB: verify spawn failing on purpose"
      exit 1
    fi
    ;;
  fail-engineer)
    # G4: the engineer spawn exits non-zero (a failed run, not a bounce)
    # on every pass — the failure-bounce must count toward the cap.
    if [ "$HIVE_AGENT" = "ic-engineer" ]; then
      log "STUB: engineer spawn failing on purpose"
      exit 1
    fi
    ;;
  bounce)
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: verify"; then
      bash "$SKILL_DIR/lib/tools/ticket-bounce.sh" "$HIVE_DEPT" "$HIVE_TICKET" \
        "stub-verifier" "Stub rejection: the diff misses every numbered acceptance criterion, ignores the edge cases the ticket calls out, and touches files the ticket never asked for. Rework before re-review." \
        >> "$AGENT_SPAWN_LOG" 2>&1
    fi
    ;;
  go)
    # Clean release: approve the ticket on verify; release-ic writes a GO
    # verdict to the sprint-state verify log on release-verify.
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: verify"; then
      bash "$SKILL_DIR/lib/tools/ticket-approve.sh" "$HIVE_DEPT" "$HIVE_TICKET" \
        "stub-verifier" "Stub approval: every numbered acceptance criterion verified, edge cases from the ticket probed, deterministic gates already green." \
        >> "$AGENT_SPAWN_LOG" 2>&1
    elif printf '%s' "$PROMPT" | grep -q -- "--- STAGE: release-verify"; then
      VLOG=$(jq -r '.release.verify_log // empty' "$COMPANY_DIR/sprints/current.json" 2>/dev/null)
      if [ -n "$VLOG" ]; then
        {
          echo "VERDICT: GO"
          echo "RATIONALE: Stub release verification: all release gates passed."
        } >> "$VLOG" 2>> "$AGENT_SPAWN_LOG"
      fi
    fi
    ;;
  nogo)
    # Release NO-GO: release-ic writes a NO-GO verdict with blockers.
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: release-verify"; then
      VLOG=$(jq -r '.release.verify_log // empty' "$COMPANY_DIR/sprints/current.json" 2>/dev/null)
      if [ -n "$VLOG" ]; then
        {
          echo "VERDICT: NO-GO"
          echo "RATIONALE: Stub release verification: the release is not shippable."
          echo "BLOCKERS:"
          echo "- Stub blocker: release candidate failed its smoke check"
        } >> "$VLOG" 2>> "$AGENT_SPAWN_LOG"
      fi
    fi
    ;;
  badverdict)
    # Release-ic writes an unparseable verdict (wrong keyword).
    if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: release-verify"; then
      VLOG=$(jq -r '.release.verify_log // empty' "$COMPANY_DIR/sprints/current.json" 2>/dev/null)
      if [ -n "$VLOG" ]; then
        {
          echo "VERDICT: MAYBE"
          echo "RATIONALE: Stub wrote a malformed verdict."
        } >> "$VLOG" 2>> "$AGENT_SPAWN_LOG"
      fi
    fi
    ;;
  happy)
    # End-to-end happy path (goal 7): tester writes the failing [TDD-RED]
    # test commit, engineer writes the [TDD-GREEN] implementation, the
    # verifier approves, the release-ic records GO.
    case "$HIVE_AGENT" in
      ic-tester)
        WT="$PROJECT_ROOT/.worktrees/$HIVE_TICKET"
        printf 'from happy_impl import works\n\ndef test_works():\n    assert works()\n' > "$WT/test_happy.py" 2>> "$AGENT_SPAWN_LOG"
        git -C "$WT" add test_happy.py 2>> "$AGENT_SPAWN_LOG"
        git -C "$WT" commit -m "[TDD-RED] $HIVE_TICKET: add failing test for works()" >> "$AGENT_SPAWN_LOG" 2>&1
        ;;
      ic-engineer)
        WT="$PROJECT_ROOT/.worktrees/$HIVE_TICKET"
        printf 'def works():\n    return True\n' > "$WT/happy_impl.py" 2>> "$AGENT_SPAWN_LOG"
        git -C "$WT" add happy_impl.py 2>> "$AGENT_SPAWN_LOG"
        git -C "$WT" commit -m "[TDD-GREEN] $HIVE_TICKET: implement works()" >> "$AGENT_SPAWN_LOG" 2>&1
        ;;
      verification-ic)
        if printf '%s' "$PROMPT" | grep -q -- "--- STAGE: verify ("; then
          bash "$SKILL_DIR/lib/tools/ticket-approve.sh" "$HIVE_DEPT" "$HIVE_TICKET" \
            "stub-verifier" "Stub approval: happy-path review - RED test added, GREEN implementation, every acceptance criterion covered, deterministic gates green." \
            >> "$AGENT_SPAWN_LOG" 2>&1
        fi
        ;;
      release-ic)
        VLOG=$(jq -r '.release.verify_log // empty' "$COMPANY_DIR/sprints/current.json" 2>/dev/null)
        if [ -n "$VLOG" ]; then
          { echo "VERDICT: GO"; echo "RATIONALE: Stub happy-path release: all release gates passed."; } >> "$VLOG" 2>> "$AGENT_SPAWN_LOG"
        fi
        ;;
    esac
    ;;
esac

# Item 7: a real engineer commits its implementation. Every code-flow
# mode commits a GREEN file so the ticket can reach in-review (the
# lifecycle now requires a new commit before that move). happy has its
# own GREEN commit inside its case branch.
case "${STUB_MODE:-noop}" in
  # only the modes whose tests drive a code flow to in-review need the
  # stub engineer to commit (happy commits inside its own branch;
  # noop / ceo-noop / vp-noop stay zero-action by design)
  fail-verify|bounce|go)
    if [ "$HIVE_AGENT" = "ic-engineer" ] && [ -n "${HIVE_TICKET:-}" ] \
       && [ -d "$PROJECT_ROOT/.worktrees/$HIVE_TICKET" ]; then
      printf 'def impl():\n    return True\n' > "$PROJECT_ROOT/.worktrees/$HIVE_TICKET/impl_stub.py" \
        2>> "$AGENT_SPAWN_LOG"
      git -C "$PROJECT_ROOT/.worktrees/$HIVE_TICKET" add impl_stub.py \
        2>> "$AGENT_SPAWN_LOG"
      git -C "$PROJECT_ROOT/.worktrees/$HIVE_TICKET" commit \
        -m "[TDD-GREEN] $HIVE_TICKET: stub implementation" >> "$AGENT_SPAWN_LOG" 2>&1
    fi
    ;;
esac

# Item 4: emit the harness-shaped final result event (num_actions is
# what the lifecycle validates after planning spawns), and for the CEO
# produce the direction file — the observable effects a real planning
# spawn has. STUB_MODES ceo-noop / vp-noop make the CEO / VPs execute
# ZERO actions (the field-run failure shape) so the verification path
# can be tested.
STUB_NA=1
case "${STUB_MODE:-noop}" in
  ceo-noop) [ "$HIVE_AGENT" = "ceo" ] && STUB_NA=0 ;;
  vp-noop)  case "$HIVE_AGENT" in vp-*) STUB_NA=0 ;; esac ;;
esac
if [ "$HIVE_AGENT" = "ceo" ] && [ "${STUB_MODE:-noop}" != "ceo-noop" ]; then
  printf '%s' '{"rationale":"stub direction","departments":{"backend":{"direction":"stub focus","seed_tickets":[]}}}' \
    | bash "$SKILL_DIR/lib/tools/sprint-direction-write.sh" >> "$AGENT_SPAWN_LOG" 2>&1 || true
fi
case "${STUB_MODE:-noop}" in
  ceo-fail-with-direction)
    # H2 regression shape (2026-12-13 field run): the direction file is
    # written and stamped, then the spawn STILL exits non-zero (in the
    # field: a false sandbox-violation verdict; any non-zero verdict
    # has this shape). The runner must not claim the direction is
    # missing.
    if [ "$HIVE_AGENT" = "ceo" ]; then
      log "STUB: ceo exiting non-zero AFTER writing the direction"
      exit 1
    fi
    ;;
esac
echo "{\"type\": \"result\", \"is_error\": false, \"subtype\": \"final\", \"num_turns\": 1, \"num_actions\": $STUB_NA, \"result\": \"stub\"}"
exit 0
'''


def _ticket_json(status):
    return json.dumps({
        "id": TICKET,
        "title": TITLE,
        "description": DESC,
        "status": status,
        "type": "feature",
        "priority": "high",
        "created_by": "test",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "sprint": "sprint-test",
        "labels": [],
    }, indent=2)


class LifecycleHarness:
    """Temp project + .company + lib copy with a stubbed agent-spawn."""

    def __init__(self, tmp_path, mode="noop", with_code_branch=False,
                 failing_tests=False,
                 failing_release_tests=False, preset_release_retries=0):
        self.root = tmp_path
        self.project = tmp_path / "proj"
        self.hive = tmp_path / "hive"
        self.spawn_log = tmp_path / "spawns.log"
        self.mode = mode

        self._build_project()
        self._build_company(failing_release_tests, preset_release_retries)
        if with_code_branch:
            self._build_code_branch(failing=failing_tests)
        self._build_hive_copy()

    def _git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd or self.project,
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr}")
        return r

    def _build_project(self):
        self.project.mkdir(parents=True, exist_ok=True)
        self._git("init", "-b", "main")
        self._git("config", "user.name", "test")
        self._git("config", "user.email", "test@example.com")
        (self.project / "README.md").write_text("test project\n")
        # F11 follow-up: release-test-suite.sh now exits 4 (NO-TESTS) when
        # no test framework is detected — a framework-less fixture project
        # would fail build-and-test and never reach the release paths these
        # tests exercise. Give every harness project a detected, PASSING
        # framework (mirrors test_bash_scripts.py's F11 fixtures).
        (self.project / "pytest.ini").write_text("[pytest]\n")
        (self.project / "test_smoke.py").write_text(
            "def test_smoke():\n    assert True\n")
        self._git("add", "README.md")
        self._git("commit", "-m", "initial commit")

    def _build_company(self, failing_release_tests, preset_release_retries):
        company = self.project / ".company"
        (company / "logs").mkdir(parents=True)
        (company / "sprints").mkdir()
        (company / "org-chart.json").write_text(json.dumps({
            "departments": {
                DEPT: {"name": "Backend", "type": "dynamic"},
                "it": {"name": "IT"},
            },
            "created_at": "2026-01-01T00:00:00Z",
        }, indent=2))
        for dept in (DEPT, "it"):
            for status in ("backlog", "sprint-current", "in-progress",
                           "in-review", "done"):
                (company / "departments" / dept / "tickets" / status).mkdir(
                    parents=True)
        if failing_release_tests:
            # Release-level (project root) test suite that FAILS.
            (self.project / "pytest.ini").write_text("")
            (self.project / "test_release.py").write_text(
                "def test_release_never_ships():\n    assert False\n")
            self._git("add", "pytest.ini", "test_release.py")
            self._git("commit", "-m", "failing release test")
        if preset_release_retries:
            (company / "sprints" / "current.json").write_text(json.dumps({
                "sprint_id": "sprint-preset",
                "started_at": "2026-01-01T00:00:00Z",
                "stage": "ceo-plan",
                "stage_started_at": "2026-01-01T00:00:00Z",
                "loop_iteration": 0,
                "release_retry_count": preset_release_retries,
                "tickets_in_sprint": [],
                "ceo_direction_path": None,
                "release": {
                    "version": None, "test_log": None, "verify_log": None,
                    "tarball": None, "sha256": None,
                    "publish_status": "pending",
                },
            }, indent=2))

    def _build_code_branch(self, failing: bool = False):
        """Worktree + feature branch with a [TDD-RED] commit so the
        TDD-RED gate passes without spawning a tester. By default the
        committed tests pass (deterministic gates go green and the
        verifier runs); with failing=True the committed test fails, so
        the tests-pass gate bounces the ticket on every pass."""
        branch = f"feature/{TICKET}"
        wt = self.project / ".worktrees" / TICKET
        self._git("worktree", "add", "-b", branch, str(wt))
        (wt / "pytest.ini").write_text("")
        assert_line = "assert False" if failing else "assert True"
        (wt / "test_tick.py").write_text(
            f"def test_alpha():\n    {assert_line}\n"
        )
        self._git("add", "-A", cwd=wt)
        self._git("commit", "-m", f"[TDD-RED] {TICKET}: add failing test first",
                  cwd=wt)

    def _build_hive_copy(self):
        # T2 (0.13): hardlink from the session base instead of a full
        # byte copy (WRITE_TARGET_DENYLIST entries arrive as real files).
        if _T2_LIB_BASE is not None:
            _t2_copy_lib(_T2_LIB_BASE, self.hive / "lib")
        else:  # pragma: no cover - only if the session fixture was skipped
            shutil.copytree(INSTALL_DIR / "lib", self.hive / "lib")
        stub = self.hive / "lib" / "core" / "agent-spawn.sh"
        stub.write_text(STUB_AGENT_SPAWN)
        stub.chmod(0o755)

    def run(self, timeout=180, extra_env=None):
        env = os.environ.copy()
        env.update({
            "HIVE_ROOT": str(self.hive),
            "AGENT_SPAWN_LOG": str(self.spawn_log),
            "STUB_MODE": self.mode,
            # Cap the main loop so the safety valve fires after a handful of
            # bounces instead of 100 - the tests only need it to trigger.
            "HIVE_MAX_LOOP_ITERATIONS": "3",
        })
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(
            ["bash", str(LIFECYCLE), str(self.project)],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        # Item 6: the lifecycle's log() now writes to stdout only (single
        # write path; the file redirect is owned by the caller). The
        # tests historically read the log lines from stderr - merge the
        # streams so those assertions keep working.
        r.stderr = (r.stderr or "") + (r.stdout or "")
        self.result = r
        return r

    @property
    def sprint_archive(self):
        """Most recent archived sprint JSON (Path; may not exist)."""
        hist = self.project / ".company" / "sprints" / "history"
        files = sorted(hist.glob("sprint-*.json"))
        return files[-1] if files else hist / ".none"

    def ticket_at(self, *status):
        for s in status:
            p = (self.project / ".company" / "departments" / DEPT / "tickets"
                 / s / f"{TICKET}.json")
            if p.exists():
                return json.loads(p.read_text())
        return None

    def spawn_blocks(self, agent=None):
        """List of (agent, stage, prompt) tuples recorded by the stub."""
        text = self.spawn_log.read_text() if self.spawn_log.exists() else ""
        out = []
        for b in text.split("=== SPAWN ")[1:]:
            header, _, rest = b.partition("\n")
            prompt, _, _ = rest.partition("=== END SPAWN")
            kv = dict(kv.split("=", 1) for kv in header.split()
                     if "=" in kv)
            if agent is None or kv.get("agent") == agent:
                out.append((kv.get("agent"), kv.get("stage"), prompt))
        return out


def test_tester_loop_is_bounded_when_no_tdd_red_commit(tmp_path):
    """Regression: when the tester never produces a [TDD-RED] commit, the
    TDD-RED phase must terminate. Previously the phase ran `while true`
    and `continue`d after each failed attempt: the 3-strike skip_tdd_red
    write went to the ticket file, but the loop checked a stale local read
    from before the loop, so the tester was re-spawned FOREVER (one spawn
    per ~second, unbounded API spend). Now: at most MAX_TESTER_ITER tester
    spawns per pass, the tdd_red_attempts counter persists at strike 3
    (possible only once the ticket is claimed into in-progress), the
    engineer takes over, and the ticket bounces on the gate loop until the
    loop-iteration safety valve defers it to backlog. release-verify then
    finds no verdict at all - which is an EXPLICIT release failure (not a
    silent NO-GO default): the stage moves to vp-review, the sprint is
    archived with verdict_error, no retry is consumed, and the ticket
    stays in backlog."""
    h = LifecycleHarness(tmp_path)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run()
    assert r.returncode == 0, r.stderr

    # No [TDD-RED] commit is ever produced (the tester is a stub), so the
    # 3-strike fallback must kick in. The ticket then bounces on the gate
    # loop; the loop-iteration safety valve defers it to backlog. With no
    # release verdict recorded, the run ends in the explicit-failure
    # path: vp-review -> archive, ticket left in backlog.
    ticket = h.ticket_at("backlog")
    assert ticket is not None, (
        f"ticket not in backlog after the safety-valve deferral. "
        f"in-progress: {h.ticket_at('in-progress')}\n"
        f"stderr: {r.stderr}"
    )
    assert "no parseable verdict" in r.stderr, (
        "release-verify did not fail explicitly on the missing verdict"
    )
    assert h.sprint_archive.exists(), "sprint was not archived"
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("verdict_error"), (
        "verdict_error was not recorded on the release"
    )
    assert data.get("release_retry_count", 0) == 0, (
        "an unparseable verdict must not consume a release retry"
    )
    assert ticket.get("tdd_red_attempts") == 3, (
        "tdd_red_attempts never reached 3 - the counter writes went to a "
        "missing file (ticket not claimed into in-progress during TDD-RED)"
    )
    assert not ticket.get("skip_tdd_red"), (
        "the 3-strike fallback set the skip_tdd_red flag - that flag is "
        "never cleared and zombie-ifies the ticket at the gates"
    )

    # The tester ran exactly 3 times IN TOTAL (all on pass 1; later passes
    # skip it via the persisted state), and every pass spawned an engineer.
    testers = h.spawn_blocks("ic-tester")
    engineers = h.spawn_blocks("ic-engineer")
    assert len(testers) == 3, f"expected 3 tester attempts, got {len(testers)}"
    assert len(engineers) == 3, (
        f"expected an engineer on every pass, got {len(engineers)}"
    )
    for _agent, _stage, prompt in testers + engineers:
        assert "--- STAGE: " in prompt
        # The prompts carry the ticket title: it is only present once the
        # ticket lives in in-progress (the scripted pre-spawn claim), where
        # TFILE points. Before the claim, a sprint-current ticket yields an
        # empty title/description in the prompt.
        assert TITLE in prompt, (
            "ticket title missing from agent prompt - ticket was not in "
            "in-progress (pre-spawn claim) when the prompt was built"
        )
    assert "--- STAGE: tdd-red" in testers[0][2]
    assert "--- STAGE: tdd-green" in engineers[0][2]

    # The 3-strike comment and the gate bounces are recorded on the ticket
    # as comments; the safety-valve deferral (in-progress -> backlog) lands
    # in the lifecycle log (ticket-move only appends comments for done /
    # in-progress moves).
    bodies = " ".join((c.get("body") or "") for c in ticket.get("comments", []))
    assert "Skipping the tester from now on" in bodies, (
        "no 3-strike tester-exhausted comment on the ticket"
    )
    # Item 7: the no-commit ticket now bounces BEFORE the gates with the
    # no-commit reason (previously it reached in-review and the gates
    # failed there); either reason proves the bounce was recorded.
    assert ("gate failure" in bodies.lower()) or \
           ("committed nothing" in bodies.lower()), (
        "no bounce reason on the ticket"
    )
    assert "no commits" in bodies.lower() or "committed nothing" in bodies.lower(), (
        "the bounce did not cite the missing commits - it bounced on "
        "the skip_tdd_red zombie gate instead of evaluating the branch"
    )
    assert "safety valve" in r.stderr.lower(), (
        "no safety-valve deferral in the lifecycle log - the bounce loop "
        f"was not bounded\nstderr: {r.stderr}"
    )


def test_verifier_crash_increments_bounce_count(tmp_path):
    """Regression (release goal A.1): when the verification IC's
    agent-spawn exits non-zero (a crash, not a bounce), sprint-lifecycle
    wrote the bounce_count increment to TFILE (the in-progress path)
    BEFORE the scripted move put the ticket back there - jq on a
    not-yet-existing file, silently lost. The ticket sat at
    bounce_count=0 in in-progress, pick_next_ticket's priority-2 bounce
    picker never saw it again, and the loop advanced to release with the
    ticket abandoned. Now the move happens first, the counter lands, and
    the ticket is re-processed every loop pass until the safety valve
    defers it."""
    h = LifecycleHarness(tmp_path, mode="fail-verify", with_code_branch=True)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run()
    assert r.returncode == 0, r.stderr

    # The verifier spawn runs once per loop pass. With the increment
    # lost, the ticket was never re-picked and exactly ONE crash bounce
    # happened; with it persisted, the ticket bounces on every pass until
    # the safety valve (3 loop iterations in the harness) defers it.
    n_crash_bounces = r.stderr.count("verifier failed (exit=")
    assert n_crash_bounces >= 2, (
        f"crash-bounced ticket was not re-processed - the bounce_count "
        f"increment did not persist ({n_crash_bounces} crash bounces)\n"
        f"stderr: {r.stderr}"
    )
    assert "safety valve" in r.stderr.lower(), (
        "no safety-valve deferral - the crash-bounced ticket was not "
        f"re-enqueued on later passes\nstderr: {r.stderr}"
    )
    # The ticket must not be abandoned in in-progress, and the release
    # bugfix cycle's sprint-fill re-promotes it after the deferral.
    assert h.ticket_at("in-progress") is None, (
        "crash-bounced ticket abandoned in in-progress with a zero "
        "bounce_count - the increment was lost"
    )
    # Not re-promoted in this run (the no-verdict release now fails
    # explicitly instead of running a bugfix cycle): the deferred ticket
    # stays in backlog for the next sprint.
    ticket = h.ticket_at("backlog")
    assert ticket is not None, (
        f"ticket not in backlog after deferral\nstderr: {r.stderr}"
    )


def test_verifier_bounce_cap_defers_and_resets_counter(tmp_path):
    """Regression (release goal A.1): the bounce-cap deferral must reset
    bounce_count on the ticket's NEW (backlog) location. ticket-bounce.sh
    moves the ticket to in-progress, so the cap check reads the right
    counter - but the scripted move to backlog then relocates the file,
    and a `del` on the old in-progress path is jq-on-a-missing-file. The
    stale counter survived the deferral, so the next sprint deferred the
    ticket on its very first bounce instead of giving it a fresh budget."""
    h = LifecycleHarness(tmp_path, mode="bounce", with_code_branch=True)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run(extra_env={"HIVE_MAX_VERIFICATION_BOUNCES": "2"})
    assert r.returncode == 0, r.stderr

    # Two verifier bounces (bc 1 then 2) hit the cap; the third loop pass
    # finds no active tickets and advances straight to release.
    assert "bounce limit exceeded" in r.stderr.lower(), (
        "per-ticket bounce cap never fired\nstderr: {r.stderr}"
    )
    assert "safety valve" not in r.stderr.lower(), (
        "the bounce cap should defer before the loop safety valve does\n"
        f"stderr: {r.stderr}"
    )
    bodies = " ".join(
        (c.get("body") or "")
        for c in (h.ticket_at("backlog") or {}).get("comments", [])
    )
    assert bodies.count("REJECTED by verification") >= 2, (
        "expected two verifier bounces before the cap deferral"
    )

    # After the deferral + bugfix-cycle re-promotion the ticket must have
    # a FRESH bounce budget: no stale bounce_count left behind.
    ticket = h.ticket_at("backlog")
    assert ticket is not None, (
        f"ticket not in backlog after the cap deferral\nstderr: {r.stderr}"
    )
    assert ticket.get("bounce_count", 0) == 0, (
        f"stale bounce_count={ticket.get('bounce_count')} survived the "
        "backlog deferral - the reset wrote to the pre-move path"
    )


def test_gate_failure_bounce_hits_per_ticket_cap(tmp_path):
    """Release goal A.2: a ticket whose deterministic gates keep failing
    (flaky test, broken branch, skip_tdd_red rework loop) bounced only
    against the GLOBAL MAX_LOOP_ITERATIONS safety valve, so one bad
    ticket could burn up to 100 loop iterations and starve the rest of
    the sprint. The gate-failure branch now applies the same per-ticket
    bounce cap (MAX_VERIFICATION_BOUNCES) as the verifier-bounce path."""
    # happy mode: the engineer commits a GREEN implementation, so the
    # ticket reaches the gates (failing_tests keeps them failing).
    h = LifecycleHarness(tmp_path, mode="happy", with_code_branch=True,
                         failing_tests=True)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run(extra_env={"HIVE_MAX_VERIFICATION_BOUNCES": "2"})
    assert r.returncode == 0, r.stderr

    # The cap must fire on the 2nd gate bounce - NOT the loop safety
    # valve (harness sets 3 loop iterations; the old code gate-bounced on
    # passes 1-3 and only then deferred via the valve).
    assert "bounce limit exceeded" in r.stderr, (
        "per-ticket bounce cap never fired on the gate-failure path"
    )
    assert "safety valve" not in r.stderr.lower(), (
        "gate-failure ticket looped to the safety valve instead of the "
        "per-ticket cap"
    )
    n_gate_bounces = r.stderr.count("gates failed (rc=")
    assert n_gate_bounces == 2, (
        f"expected exactly 2 gate bounces before cap deferral, saw "
        f"{n_gate_bounces}"
    )

# ─────────────────────────────────────────────────────────────────────────────
# A.3 — Release pipeline terminal paths
#
# The release pipeline (build-and-test → release-verify → publish →
# vp-review → archive) is ~900 lines' worth of state machine that the
# earlier tests only exercised incidentally (no verdict → NO-GO). These
# scenario tests drive each terminal path end-to-end: clean GO release,
# NO-GO retry, retry-cap → vp-review. (The safety-valve deferral path is
# covered by the tester-loop / gate-bounce tests above.)
# ─────────────────────────────────────────────────────────────────────────────

def test_clean_release_terminal_path(tmp_path):
    """Release goal A.3: ticket work verified + approved, release
    verdict GO, publish attempted, sprint archived and a new sprint
    started. The whole terminal path, start to finish."""
    h = LifecycleHarness(tmp_path, mode="go", with_code_branch=True)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run()
    assert r.returncode == 0, r.stderr

    # The ticket reached done through the verifier's atomic approval; the
    # sprint-end sweep (sprint-archive-done.sh) then moves done -> archive.
    ticket = h.ticket_at("done", "archive")
    assert ticket is not None, (
        f"ticket did not reach done/archive\nstderr: {r.stderr[-800:]}"
    )
    assert ticket.get("status") == "done"
    assert ticket.get("verified_by") == "stub-verifier"
    assert ticket.get("gates_passed") is True

    # B.6: the security-clean gate skipped (no audit tool in the sandbox)
    # and the skip must be explicit in the gate record - a detail that
    # names the stack and what to install, never a bare "no tool" that
    # reads like a pass.
    gates_file = (h.project / ".company" / "departments" / DEPT
                  / "components" / TICKET / "gates.json")
    assert gates_file.exists(), "gates.json was not written"
    gates = json.loads(gates_file.read_text())["gates"]
    sec = gates.get("security-clean", {})
    assert sec.get("status") == "skip", (
        f"expected security-clean to skip in the sandbox, got "
        f"{sec.get('status')}"
    )
    assert "NOT scanned" in sec.get("detail", ""), (
        f"skip detail does not say the audit was skipped: "
        f"{sec.get('detail')}"
    )
    assert "install:" in sec.get("detail", ""), (
        f"skip detail does not say what to install: {sec.get('detail')}"
    )

    # GO was parsed and the sprint archived with the release record.
    assert h.sprint_archive.exists(), (
        f"sprint was not archived\nstderr: {r.stderr[-800:]}"
    )
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("stage") == "complete"
    rel = data.get("release", {})
    assert rel.get("verdict") == "GO"
    # No tarball exists in the sandbox, so the publish attempt fails
    # cleanly - the stage still records that it was attempted.
    assert rel.get("publish_status") in ("published", "failed")
    assert "release published" in r.stderr or "release-publish FAILED" in r.stderr

    # A fresh sprint must have started for the next round.
    current = json.loads(
        (h.project / ".company" / "sprints" / "current.json").read_text()
    )
    assert current.get("stage") == "ceo-plan"
    assert current.get("sprint_id") != data.get("sprint_id")


def test_no_go_retry_terminal_path(tmp_path):
    """Release goal A.3: a NO-GO verdict consumes one release retry and
    re-enters the bugfix cycle (fresh planning + sprint-fill) instead of
    archiving the sprint."""
    h = LifecycleHarness(tmp_path, mode="nogo")
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket

    r = h.run()
    assert r.returncode == 0, r.stderr

    # NO-GO was parsed and the bugfix cycle re-entered.
    assert "release-verify NO-GO" in r.stderr, (
        f"NO-GO verdict not processed\nstderr: {r.stderr[-800:]}"
    )
    assert "running bugfix cycle (attempt 1)" in r.stderr

    # The retry was counted and the sprint re-armed for another pass.
    state = json.loads((h.project / ".company" / "sprints" / "current.json").read_text())
    assert state.get("release_retry_count") == 1
    assert state.get("stage") == "tdd-red"
    assert not h.sprint_archive.exists(), (
        "a NO-GO sprint must not be archived on the first retry"
    )


def test_retry_cap_terminal_path(tmp_path):
    """Release goal A.3: once the release retry cap is exceeded the
    lifecycle stops retrying and defers to vp-review with the failure
    recorded (publish_status=failed) - the operator / VPs surface the
    blocker instead of the loop churning forever."""
    h = LifecycleHarness(tmp_path, mode="nogo", preset_release_retries=3)
    # HIVE_MAX_RELEASE_RETRIES defaults to 3; the next retry would be 4.
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket

    r = h.run()
    assert r.returncode == 0, r.stderr

    assert "retry cap exceeded" in r.stderr, (
        f"retry cap not enforced\nstderr: {r.stderr[-800:]}"
    )
    # After the cap the run still finishes through vp-review and the
    # sprint is archived with the failure recorded; a fresh sprint starts.
    assert h.sprint_archive.exists(), (
        f"sprint was not archived\nstderr: {r.stderr[-800:]}"
    )
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release_retry_count") == 4
    assert data.get("release", {}).get("publish_status") == "failed"
    assert data.get("release", {}).get("verdict") == "NO-GO"
    current = json.loads(
        (h.project / ".company" / "sprints" / "current.json").read_text()
    )
    assert current.get("stage") == "ceo-plan"
    assert current.get("sprint_id") != data.get("sprint_id")


def test_skip_tdd_red_honoured_and_cleared_at_done(tmp_path):
    """Release goal A.4: skip_tdd_red=true means the tester is skipped
    (the engineer works the ticket directly) when no [TDD-RED] commit
    exists yet, and when the ticket eventually reaches done the flag
    must be CLEARED - otherwise a re-promoted ticket skips the RED
    stage again in the next sprint."""
    # Part 1: the flag is honoured - no tester spawns at all.
    h1 = LifecycleHarness(tmp_path / "p1", mode="noop")
    tf1 = (h1.project / ".company" / "departments" / DEPT / "tickets"
           / "sprint-current" / f"{TICKET}.json")
    d1 = json.loads(_ticket_json("sprint-current"))
    d1["skip_tdd_red"] = True
    tf1.write_text(json.dumps(d1, indent=2))
    r1 = h1.run()
    assert r1.returncode == 0, r1.stderr
    assert "skipping tester (skip_tdd_red=true" in r1.stderr, (
        f"skip_tdd_red was not honoured\nstderr: {r1.stderr[:400]}"
    )
    assert "spawning ic-cycle-tester" not in r1.stderr, (
        "tester was spawned despite skip_tdd_red=true"
    )

    # Part 2: the flag is cleared when the ticket reaches done.
    h2 = LifecycleHarness(tmp_path / "p2", mode="go", with_code_branch=True)
    tf2 = (h2.project / ".company" / "departments" / DEPT / "tickets"
           / "sprint-current" / f"{TICKET}.json")
    d2 = json.loads(_ticket_json("sprint-current"))
    d2["skip_tdd_red"] = True
    tf2.write_text(json.dumps(d2, indent=2))
    r2 = h2.run()
    assert r2.returncode == 0, r2.stderr
    ticket = h2.ticket_at("done", "archive")
    assert ticket is not None, (
        f"ticket did not reach done\nstderr: {r2.stderr[-400:]}"
    )
    assert "skip_tdd_red" not in ticket, (
        "skip_tdd_red survived the done move - it would skip the RED "
        "stage again on a future re-promotion"
    )

def test_unparseable_release_verdict_fails_explicitly(tmp_path):
    """Release goal B.5: a malformed release-ic verdict (wrong keyword)
    must fail the release EXPLICITLY - no silent NO-GO default, no retry
    consumed, verdict_error + publish_status=failed recorded, stage
    vp-review so the operator sees it."""
    h = LifecycleHarness(tmp_path, mode="badverdict")
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    r = h.run()
    assert r.returncode == 0, r.stderr

    assert "no parseable verdict" in r.stderr, (
        f"malformed verdict was not surfaced\nstderr: {r.stderr[-500:]}"
    )
    assert "NO-GO" not in r.stderr.replace("no parseable", ""), (
        "the malformed verdict was treated as a NO-GO decision"
    )
    assert h.sprint_archive.exists(), "sprint was not archived"
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("verdict_error"), (
        "verdict_error missing from the archived release"
    )
    assert data.get("release", {}).get("publish_status") == "failed"
    assert data.get("release", {}).get("verdict") is None
    assert data.get("release_retry_count", 0) == 0
    current = json.loads(
        (h.project / ".company" / "sprints" / "current.json").read_text()
    )
    assert current.get("stage") == "ceo-plan"


def test_verify_log_is_per_sprint(tmp_path):
    """B1: the verify log is per sprint. The old path
    (releases/unversioned-verify.log) was shared by EVERY unversioned sprint
    and appended across runs, so a VERDICT: GO written by sprint N was
    parseable inside sprint N+1. The path is now keyed by sprint id — two
    consecutive unversioned sprints carry distinct verify-log paths, and a
    VERDICT line pre-seeded into the old shared path is NOT picked up by the
    new per-sprint file (a release with a silent verdict still fails
    explicitly)."""
    h = LifecycleHarness(tmp_path, mode="go", with_code_branch=True)
    _seed_ticket(h)
    r1 = h.run()
    assert r1.returncode == 0, r1.stderr

    s1 = json.loads(h.sprint_archive.read_text())
    sid1 = s1["sprint_id"]
    rel_dir = h.project / ".company" / "releases"
    vlog1 = s1.get("release", {}).get("verify_log")
    assert vlog1 and f"{sid1}-unversioned-verify.log" in vlog1, (
        f"sprint 1 verify log is not per-sprint: {vlog1!r}" 
    )
    assert (rel_dir / f"{sid1}-unversioned-verify.log").is_file(), (
        f"per-sprint verify log missing: {rel_dir / (sid1 + '-unversioned-verify.log')}" 
    )
    assert s1.get("release", {}).get("verdict") == "GO"
    assert not (rel_dir / "unversioned-verify.log").exists(), (
        "the old SHARED unversioned verify log was created"
    )

    # Second consecutive unversioned sprint → a distinct verify-log path.
    _seed_ticket(h)
    r2 = h.run()
    assert r2.returncode == 0, r2.stderr
    s2 = json.loads(h.sprint_archive.read_text())
    sid2 = s2["sprint_id"]
    assert sid2 != sid1, "the second run must archive a new sprint"
    vlog2 = s2.get("release", {}).get("verify_log")
    assert vlog2 and f"{sid2}-unversioned-verify.log" in vlog2, (
        f"sprint 2 verify log is not per-sprint: {vlog2!r}" 
    )
    assert vlog2 != vlog1, "two consecutive sprints shared a verify log"
    assert (rel_dir / f"{sid2}-unversioned-verify.log").is_file()
    assert s2.get("release", {}).get("verdict") == "GO"

    # A VERDICT line pre-seeded into the OLD shared path is invisible to the
    # next sprint: a release-IC that writes nothing must fail explicitly —
    # under the old shared path the seeded GO would have been parsed as this
    # sprint's verdict (grep -m1 of a file that already contained a GO).
    (rel_dir / "unversioned-verify.log").write_text(
        "VERDICT: GO\n"
        "RATIONALE: seeded into the old shared path by a prior sprint.\n"
    )
    _seed_ticket(h)
    h.mode = "noop"  # release-IC writes no verdict this pass
    r3 = h.run()
    assert r3.returncode == 0, r3.stderr
    assert "no parseable verdict" in r3.stderr, (
        f"the seeded GO in the old shared path was picked up (or no verify ran)\n"
        f"stderr: {r3.stderr[-500:]}"
    )
    s3 = json.loads(h.sprint_archive.read_text())
    rel3 = s3.get("release", {})
    assert rel3.get("verdict") is None, (
        f"sprint 3 inherited a verdict from the old shared path: {rel3}" 
    )
    assert rel3.get("publish_status") == "failed"
    # The per-sprint file for sprint 3 exists and carries NO verdict line.
    vlog3_file = rel_dir / f"{s3['sprint_id']}-unversioned-verify.log"
    assert vlog3_file.is_file()
    assert "VERDICT:" not in vlog3_file.read_text()

def _seed_current_state(h, retries=0):
    """Write .company/sprints/current.json with the given retry count so
    the release build fields can be seeded before h.run()."""
    state = {
        "sprint_id": "sprint-preset",
        "started_at": "2026-01-01T00:00:00Z",
        "stage": "ceo-plan",
        "stage_started_at": "2026-01-01T00:00:00Z",
        "loop_iteration": 0,
        "release_retry_count": retries,
        "tickets_in_sprint": [],
        "ceo_direction_path": None,
        "release": {
            "version": None, "test_log": None, "verify_log": None,
            "tarball": None, "sha256": None,
            "publish_status": "pending",
        },
    }
    (h.project / ".company" / "sprints" / "current.json").write_text(
        json.dumps(state, indent=2))


def _seed_ticket(h, status="sprint-current"):
    """A1: a zero-work sprint now idles instead of falling through to the
    release pipeline, so every test that drives the release path needs a
    ticket in the sprint (the ticket bounces to backlog under the noop
    stub — that is what makes the release pipeline reachable)."""
    f = (h.project / ".company" / "departments" / DEPT / "tickets"
         / status / f"{TICKET}.json")
    f.write_text(_ticket_json(status))


def _seed_release_build(h):
    """Mark the sprint state as having a real build (version + tarball +
    sha256 all present on disk) so release-publish-runner.sh passes its
    prechecks and WOULD invoke the publisher."""
    tarball = h.project / "release.tar.gz"
    tarball.write_bytes(b"fake-tarball")
    sha = h.project / "release.tar.gz.sha256"
    sha.write_text("0" * 64 + "  release.tar.gz\n")
    f = h.project / ".company" / "sprints" / "current.json"
    state = json.loads(f.read_text())
    state["release"]["version"] = "9.9.9-test"
    state["release"]["tarball"] = str(tarball)
    state["release"]["sha256"] = str(sha)
    f.write_text(json.dumps(state, indent=2))


def _fake_publisher(h):
    """Point the publish runner at a recording fake publisher via
    HIVE_CONFIG. Returns (config_path, marker_path); the marker appears
    only if the publisher is actually invoked."""
    publisher = h.root / "fake-publisher.sh"
    marker = h.root / "published.marker"
    publisher.write_text(
        f"#!/usr/bin/env bash\n"
        f"echo \"PUBLISHED $*\" >> \"{marker}\"\n"
        f"exit 0\n"
    )
    publisher.chmod(0o755)
    cfg = h.root / "config.toml"
    cfg.write_text(f'[release]\npublisher_script = "{publisher}"\n')
    return str(cfg), marker


def _blocker_tickets_in_it_backlog(h):
    """RELEASE-BLOCKER tickets currently sitting in the it dept backlog."""
    out = []
    d = h.project / ".company" / "departments" / "it" / "tickets" / "backlog"
    if d.exists():
        for f in d.glob("*.json"):
            data = json.loads(f.read_text())
            if "RELEASE-BLOCKER" in (data.get("title") or ""):
                out.append(data)
    return out


def test_release_retry_cap_never_publishes_and_files_blocker_ticket(tmp_path):
    """A release that is ruled NO-GO past the retry cap must NOT fall
    through to release-publish — with a real tarball in state the old
    code handed it to the publisher anyway, and a successful publish
    overwrote publish_status back to 'published'. It must also file a
    visible RELEASE-BLOCKER ticket (the old code 'moved' a ticket id no
    code path ever creates, so the blockage was invisible to planning)."""
    h = LifecycleHarness(tmp_path, mode="nogo", preset_release_retries=3)
    # The retry cap is 3; the next NO-GO is retry 4 -> cap exceeded.
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    _seed_release_build(h)
    cfg, marker = _fake_publisher(h)

    r = h.run(extra_env={"HIVE_CONFIG": cfg})
    assert r.returncode == 0, r.stderr
    assert "retry cap exceeded" in r.stderr, r.stderr[-800:]

    # The publisher must NEVER be invoked for a blocked release.
    assert not marker.exists(), (
        "release-publish ran for a retry-capped (NO-GO) release"
    )

    # The archived sprint records the failure, not a phantom publish.
    assert h.sprint_archive.exists(), r.stderr[-800:]
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("publish_status") == "failed"
    assert data.get("release", {}).get("verdict") == "NO-GO"

    # The blockage is visible to the next sprint's planning.
    blockers = _blocker_tickets_in_it_backlog(h)
    assert len(blockers) == 1, (
        f"expected exactly one RELEASE-BLOCKER ticket in the it backlog, "
        f"got {len(blockers)}"
    )


def test_unparseable_verdict_never_publishes(tmp_path):
    """B.5 follow-up: an unparseable release-ic verdict marks the release
    failed and goes to vp-review — but the old code then fell through to
    release-publish. With a real tarball + working publisher in place, a
    build that could NOT be verified still got published (publish_status
    flipped failed -> published). Unverifiable releases must never ship."""
    h = LifecycleHarness(tmp_path, mode="badverdict")
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    _seed_current_state(h, retries=0)
    _seed_release_build(h)
    cfg, marker = _fake_publisher(h)

    r = h.run(extra_env={"HIVE_CONFIG": cfg})
    assert r.returncode == 0, r.stderr
    assert "no parseable verdict" in r.stderr, r.stderr[-800:]

    assert not marker.exists(), (
        "release-publish ran despite an unparseable (unverifiable) verdict"
    )

    assert h.sprint_archive.exists(), r.stderr[-800:]
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("publish_status") == "failed"
    assert data.get("release", {}).get("verdict_error")
    assert data.get("release_retry_count", 0) == 0


def test_build_failure_retry_cap_skips_release_verify(tmp_path):
    """When build-and-test fails past the retry cap there is no build to
    review: the release-ic must not spawn at all (the old code fell
    through and spawned it on a phantom build, whose empty verdict then
    logged a spurious 'no parseable verdict' failure), and publish must
    be skipped too. The blockage is still filed as a ticket."""
    h = LifecycleHarness(tmp_path, mode="noop",
                         failing_release_tests=True,
                         preset_release_retries=3)
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    _seed_release_build(h)
    cfg, marker = _fake_publisher(h)

    r = h.run(extra_env={"HIVE_CONFIG": cfg})
    assert r.returncode == 0, r.stderr
    assert "retry cap exceeded" in r.stderr, r.stderr[-800:]

    assert h.spawn_blocks("release-ic") == [], (
        "release-ic spawned to review a build that never existed"
    )
    assert not marker.exists(), "release-publish ran for a failed build"

    assert h.sprint_archive.exists(), r.stderr[-800:]
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("publish_status") == "failed"
    assert len(_blocker_tickets_in_it_backlog(h)) == 1


def test_stage_machine_tracks_each_stage(tmp_path):
    """sprint-state's .stage is the dispatch contract: ticket-move.sh keys
    the VP rejection window off it (vp-plan/vp-review only), and startup
    uses it to decide re-plan vs resume. The lifecycle used to leave the
    stage at 'ceo-plan' through the whole first pass — so VP rejections
    during their own planning stage were denied, and every relaunch
    re-ran CEO + VP planning on an already-planned sprint. Each stage must
    be recorded as it runs."""
    h = LifecycleHarness(tmp_path, mode="noop")  # one ticket: plan -> ticket loop -> release
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    r = h.run()
    assert r.returncode == 0, r.stderr
    spawns = h.spawn_blocks()
    by_agent = {}
    for agent, stage, _ in spawns:
        by_agent.setdefault(agent, []).append(stage)

    assert by_agent.get("ceo", ["?"])[0] == "ceo-plan", by_agent.get("ceo")
    vp_stages = [s for a, ss in by_agent.items() if a.startswith("vp-") for s in ss]
    assert "vp-plan" in vp_stages, (
        f"VPs did not spawn at stage vp-plan (rejection window is broken): {vp_stages}"
    )
    assert "vp-review" in vp_stages, vp_stages
    rel = by_agent.get("release-ic")
    assert rel and rel[0] == "release-verify", rel


def test_relance_on_planned_sprint_skips_planning(tmp_path):
    """A relaunch on an in-progress sprint (stage != ceo-plan — e.g. after
    the bugfix cycle's exit 0, which already re-planned inline, or after a
    crash) must resume the ticket loop, NOT re-run CEO + VP planning: the
    old code double-spent the CEO and every VP on every bugfix cycle and
    risked duplicate ticket filings."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)  # A1: zero-work sprints idle; the release path needs a ticket
    _seed_current_state(h, retries=0)
    f = h.project / ".company" / "sprints" / "current.json"
    state = json.loads(f.read_text())
    state["stage"] = "tdd-red"  # as a crash-relaunch / bugfix relaunch would see it
    f.write_text(json.dumps(state, indent=2))

    r = h.run()
    assert r.returncode == 0, r.stderr
    spawns = h.spawn_blocks()
    assert not any(a == "ceo" for a, _, _ in spawns), (
        "CEO re-planned an already-planned sprint on relaunch"
    )
    assert not any(a.startswith("vp-") and s == "vp-plan"
                   for a, s, _ in spawns), (
        "VPs re-ran planning on an already-planned sprint"
    )
    # The release path still ran to completion and the sprint archived.
    assert h.sprint_archive.exists()


def test_relance_at_vp_plan_replans_not_skips(tmp_path):
    """F9 (overnight run 2026-12-12): the halt landed INSIDE vp-plan —
    the CEO direction exists, but the VP plans never completed and
    sprint-fill never ran. The old resume skipped straight to the ticket
    loop (\"sprint already planned\" was a lie — only the CEO plan had
    run) and burned a whole sprint with zero tickets. A relaunch at
    stage=vp-plan must re-run the VP plans and the fill, but NOT the CEO
    plan (the direction already exists)."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)
    _seed_current_state(h, retries=0)
    f = h.project / ".company" / "sprints" / "current.json"
    state = json.loads(f.read_text())
    state["stage"] = "vp-plan"
    f.write_text(json.dumps(state, indent=2))

    r = h.run(timeout=240)
    assert r.returncode == 0, r.stderr
    assert "re-running VP plans" in r.stderr, r.stderr[-2000:]
    spawns = h.spawn_blocks()
    vp_plan = [a for a, s, _ in spawns if s == "vp-plan"]
    assert vp_plan, f"VP plans did not re-run on vp-plan relaunch: {spawns}"
    assert not any(a == "ceo" for a, _, _ in spawns), (
        "CEO re-planned on a vp-plan relaunch — the direction exists")


def test_relance_at_bugfix_plans_replans(tmp_path):
    """F9 companion: the same gap inside the bugfix cycle — a halt at
    ceo-bugfix-plan / vp-bugfix-plan must re-run the missing planning
    instead of skipping to the ticket loop with no bugfix tickets filed."""
    for stage in ("ceo-bugfix-plan", "vp-bugfix-plan"):
        h = LifecycleHarness(tmp_path / stage, mode="noop")
        _seed_ticket(h)
        _seed_current_state(h, retries=0)
        f = h.project / ".company" / "sprints" / "current.json"
        state = json.loads(f.read_text())
        state["stage"] = stage
        f.write_text(json.dumps(state, indent=2))

        r = h.run(timeout=240)
        assert r.returncode == 0, r.stderr
        assert "planning incomplete; re-running it" in r.stderr, (
            f"{stage}: {r.stderr[-2000:]}")
        spawns = h.spawn_blocks()
        by_agent = {}
        for a, s, _ in spawns:
            by_agent.setdefault(a, []).append(s)
        if stage == "ceo-bugfix-plan":
            assert by_agent.get("ceo", ["?"])[0] == "ceo-bugfix-plan", (
                by_agent.get("ceo"))
        else:
            assert not any(a == "ceo" for a, _, _ in spawns), (
                "CEO re-planned on a vp-bugfix-plan relaunch")
        vp_stages = [s for a, s, _ in spawns if a.startswith("vp-")]
        assert "vp-bugfix-plan" in vp_stages, (
            f"{stage}: VP bugfix planning did not re-run: {spawns}")


# ── W5 (0.23): the managers' goal reaches the implementer ──────────

def _seed_direction(h, depts):
    """Write the sprint's direction doc (the managers' goal file) and
    point ceo_direction_path at it, relaunching at the ticket loop
    (stage tdd-red) so the CEO/VP planning stages — and their stub
    direction write — do not clobber the seeded doc."""
    d = h.project / ".company" / "sprints" / "sprint-preset-direction.json"
    d.write_text(json.dumps({"rationale": "stub direction",
                             "departments": depts}, indent=2))
    f = h.project / ".company" / "sprints" / "current.json"
    state = json.loads(f.read_text())
    state["ceo_direction_path"] = str(d)
    state["stage"] = "tdd-red"
    f.write_text(json.dumps(state, indent=2))
    return d


def _seed_it_ticket(h, status="sprint-current"):
    """A ticket in the it dept — the harness's other dept, which the
    legacy name list (and no org-chart kind) resolves to deliverable.
    The doer pipeline for it is the deliverable one (ic-admin)."""
    f = (h.project / ".company" / "departments" / "it" / "tickets"
         / status / f"{TICKET}.json")
    f.write_text(_ticket_json(status))


def _marker_above_ticket(prompt, marker):
    """Assert the direction marker is in the prompt AND above the
    ticket row (the ticket is the WHAT, the goal is the WHY — the
    goal block precedes the title/description/AC)."""
    assert "GOAL CONTEXT" in prompt, \
        "no GOAL CONTEXT block in the doer prompt"
    assert marker in prompt, \
        f"the dept's direction marker is missing from the doer prompt"
    assert prompt.index(marker) < prompt.index("Ticket: "), \
        "the goal context must be ABOVE the ticket row in the prompt"


def test_goal_context_reaches_deliverable_doer(tmp_path):
    """W5: the deliverable doer (ic-admin) reads the managers' goal for
    its dept above the ticket row in the stage prompt. The round entry
    is untouched — the implementer is still a NEW spawn per ticket per
    stage; this only routes the managers' file to that spawn."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_it_ticket(h)
    _seed_current_state(h)
    _seed_direction(h, {"it": {"direction":
        "BETTER-TOGETHER-ALPHA: ship the onboarding playbook end to end."}})

    r = h.run()
    assert r.returncode == 0, r.stderr

    admins = h.spawn_blocks("ic-admin")
    assert len(admins) >= 1, (
        f"the deliverable doer (ic-admin) was never spawned: "
        f"{[(a, s) for a, s, _ in h.spawn_blocks()]}")
    for _agent, _stage, prompt in admins:
        _marker_above_ticket(
            prompt, "BETTER-TOGETHER-ALPHA: ship the onboarding playbook end to end.")
        # the ticket row itself still leads the work section
        assert "Ticket: " in prompt and TITLE in prompt


def test_goal_context_reaches_code_doers(tmp_path):
    """W5: the code leg's doer prompts (the tdd-red tester and the
    tdd-green engineer) carry the dept's direction too — the same
    GOAL-CONTEXT block, both kinds. The code pipeline is otherwise
    untouched: tester first, engineer after (no [TDD-RED] commit is
    produced by the noop stub, so the engineer takes over)."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)
    _seed_current_state(h)
    _seed_direction(h, {"backend": {"direction":
        "CALC-CORE-OCTANE: harden the math core before the next cut."}})

    r = h.run()
    assert r.returncode == 0, r.stderr

    testers = h.spawn_blocks("ic-tester")
    engineers = h.spawn_blocks("ic-engineer")
    assert len(testers) >= 1 and len(engineers) >= 1, (
        f"expected tester and engineer spawns, got: "
        f"{[(a, s) for a, s, _ in h.spawn_blocks()]}")
    for _agent, _stage, prompt in testers + engineers:
        _marker_above_ticket(
            prompt, "CALC-CORE-OCTANE: harden the math core before the next cut.")


def test_goal_context_names_missing_direction(tmp_path):
    """W5: when no direction doc exists (the CEO plan failed
    verification — ceo_direction_path unset), the block says so rather
    than inventing a goal: the doer prompt names the missing doc and
    carries no GOAL CONTEXT section of the marked kind."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_it_ticket(h)
    _seed_current_state(h)  # ceo_direction_path stays None
    f = h.project / ".company" / "sprints" / "current.json"
    state = json.loads(f.read_text())
    state["stage"] = "tdd-red"
    f.write_text(json.dumps(state, indent=2))

    r = h.run()
    assert r.returncode == 0, r.stderr

    admins = h.spawn_blocks("ic-admin")
    assert len(admins) >= 1, "the deliverable doer was never spawned"
    for _agent, _stage, prompt in admins:
        assert "GOAL CONTEXT: no direction document was written by the CEO" \
            in prompt, (
            "a missing direction doc must be named in the prompt rather "
            "than invented")
        assert "(from the CEO's direction document)" not in prompt


def test_full_happy_path_forward_flow(tmp_path):
    """Release goal 7: one green-path run that drives a full ticket
    forward — create -> claim -> TDD-RED (tester writes the failing test
    commit) -> TDD-GREEN (engineer writes the implementation) -> gates
    pass -> verify-approve -> done -> release GO -> archive. The existing
    scenario tests mostly cover failure/bounce corners; this proves the
    intended forward path works start to finish."""
    h = LifecycleHarness(tmp_path, mode="happy")
    # Test infrastructure committed to main so BOTH the worktree gates
    # (pytest in the branch) and the release build-and-test (pytest at the
    # project root) find a framework with passing tests.
    (h.project / "pytest.ini").write_text("")
    (h.project / "test_root.py").write_text("def test_ok():\n    assert True\n")
    h._git("add", "pytest.ini", "test_root.py")
    h._git("commit", "-m", "test infrastructure")

    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run()
    assert r.returncode == 0, r.stderr

    # Exactly one tester pass and one engineer pass - no bounce loop.
    testers = h.spawn_blocks("ic-tester")
    engineers = h.spawn_blocks("ic-engineer")
    assert len(testers) == 1, f"expected 1 tester spawn, got {len(testers)}"
    assert len(engineers) == 1, (
        f"expected 1 engineer spawn, got {len(engineers)}"
    )

    # The branch carries a RED commit before a GREEN commit.
    wt = h.project / ".worktrees" / TICKET
    # Full branch history, not `main..HEAD`: with no remote configured the
    # done-move merges the branch into main locally (the pr-side-effects
    # no-remote fallback, 2026-12-14), so the range against main is empty
    # exactly when the pipeline worked.
    log = subprocess.run(
        ["git", "-C", str(wt), "log", "--format=%s"],
        capture_output=True, text=True, timeout=30,
    ).stdout
    red_i = log.find("[TDD-RED]")
    green_i = log.find("[TDD-GREEN]")
    assert red_i != -1, "no [TDD-RED] commit on the branch"
    assert green_i != -1, "no [TDD-GREEN] commit on the branch"

    # The no-remote local merge landed the work on main.
    main_log = subprocess.run(
        ["git", "-C", str(h.project), "log", "main", "--format=%s"],
        capture_output=True, text=True, timeout=30,
    ).stdout
    assert "[TDD-GREEN]" in main_log, \
        f"feature work never merged into main:\n{main_log[:300]}"

    # The ticket went done through the verifier's approval (then the
    # sprint-end sweep archives it).
    ticket = h.ticket_at("done", "archive")
    assert ticket is not None, f"ticket did not reach done\nstderr: {r.stderr[-600:]}"
    assert ticket.get("status") == "done"
    assert ticket.get("verified_by") == "stub-verifier"
    assert ticket.get("gates_passed") is True

    # Gates actually ran and passed (tests-pass is real: pytest in the
    # worktree); security-clean skipped with a visible detail.
    gates_file = (h.project / ".company" / "departments" / DEPT / "components"
                  / TICKET / "gates.json")
    assert gates_file.exists(), "gates.json missing - gates never ran"
    gates = json.loads(gates_file.read_text())["gates"]
    assert gates["tests-pass"]["status"] == "pass"
    assert gates["security-clean"]["status"] == "skip"
    assert "NOT scanned" in gates["security-clean"]["detail"]

    # The release ran clean: GO verdict, sprint archived.
    assert h.sprint_archive.exists(), (
        f"sprint was not archived\nstderr: {r.stderr[-600:]}"
    )
    data = json.loads(h.sprint_archive.read_text())
    assert data.get("release", {}).get("verdict") == "GO"

    # No verifier bounces anywhere along the way.
    assert "bounced by verifier" not in r.stderr, (
        "the happy path bounced - it should have gone straight through"
    )


# ── Item 4: post-spawn verification of planning spawns ─────────────────
# A planning spawn that exits 0 but executed zero actions (and, for the
# CEO, wrote no direction file) is NOT a completed plan — the 2026-11-06
# field run's CEO ended exactly that way and the sprint ran directionless.
# The lifecycle must retry once, warn, and never log "completed
# successfully" for an unverified plan.

def _lifecycle_log(h):
    p = h.project / ".company" / "logs" / "sprint-lifecycle.log"
    text = p.read_text(errors="replace") if p.exists() else ""
    # Item 6: log() writes to stdout only (the file redirect is owned by
    # the caller); the test run captures that stdout.
    if getattr(h, "result", None) is not None:
        text += (h.result.stdout or "")
    return text


def test_ceo_noop_plan_is_retried_and_warned(tmp_path):
    """CEO spawn exits 0, zero actions, no direction file: the lifecycle
    retries ONCE, logs the unverified plan loudly, and proceeds without
    direction (the VPs still plan) instead of claiming success."""
    h = LifecycleHarness(tmp_path, mode="ceo-noop")
    _seed_ticket(h)  # A1: a zero-work sprint idles; the run needs work to end
    h.run(timeout=240)
    log = _lifecycle_log(h)
    ceo_spawns = [b for b in h.spawn_blocks() if b[0] == "ceo"]
    assert len(ceo_spawns) == 2, \
        f"expected an initial plan + exactly one retry, got {len(ceo_spawns)} ceo spawns"
    assert "CEO plan UNVERIFIED" in log, log[-3000:]
    assert "CEO plan: retrying once" in log, log[-3000:]
    assert "CEO plan not verified after retry" in log, log[-3000:]
    assert "completed successfully" not in log
    # The sprint still continues: the VPs plan after the unverified round.
    assert any(b[0].startswith("vp-") for b in h.spawn_blocks()), \
        "VPs did not plan after the unverified CEO round"


def test_vp_noop_plans_are_retried_and_warned(tmp_path):
    """Every VP that exits 0 with zero actions is retried exactly once
    (the field run's 4/6 VPs ended that way) and the round is accepted
    with a warning, not silently."""
    h = LifecycleHarness(tmp_path, mode="vp-noop")
    _seed_ticket(h)  # A1: a zero-work sprint idles; the run needs work to end
    h.run(timeout=240)
    log = _lifecycle_log(h)
    counts = {}
    for agent, stage, _ in h.spawn_blocks():
        if agent.startswith("vp-") and stage == "vp-plan":
            counts[agent] = counts.get(agent, 0) + 1
    assert counts, "no VP spawns recorded"
    assert all(c == 2 for c in counts.values()), \
        f"each unverified VP should be retried exactly once: {counts}"
    assert "plan UNVERIFIED" in log, log[-3000:]
    assert "retrying once" in log, log[-3000:]


def test_verified_plans_are_not_retried(tmp_path):
    """A verified planning round (num_actions > 0 + direction file for
    the CEO) is accepted on the first attempt — no retry, and the
    'verified' log line names the observable effect."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)  # A1: a zero-work sprint idles; the run needs work to end
    h.run(timeout=240)
    log = _lifecycle_log(h)
    ceo_spawns = [b for b in h.spawn_blocks() if b[0] == "ceo"]
    assert len(ceo_spawns) == 1, "a verified CEO plan must not be retried"
    assert "CEO plan completed and verified" in log, log[-3000:]
    assert "UNVERIFIED" not in log
    # After the run the sprint is ARCHIVED (the lifecycle starts a fresh
    # shell in ceo-plan) — assert on the archived sprint.
    arch = h.sprint_archive
    assert arch.exists(), "sprint was not archived"
    state = json.loads(arch.read_text())
    direction = state.get("ceo_direction_path")
    assert direction and direction != "null", state
    assert Path(direction).exists(), f"direction file missing: {direction}"


def test_engineer_without_commit_bounces_not_in_review(tmp_path):
    """Item 7: an engineer that exits 0 without a new commit must not
    reach in-review. The field run moved HR-0002 to in-review 21 s
    after a zero-action engineer, and the RED-only branch then passed
    the gates. The ticket bounces with the no-commit reason and the
    per-ticket bounce cap defers it to backlog."""
    h = LifecycleHarness(tmp_path, mode="noop", with_code_branch=True,
                         failing_tests=False)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run(extra_env={"HIVE_MAX_VERIFICATION_BOUNCES": "2"})
    assert r.returncode == 0, r.stderr
    assert "engineer exited 0 but added no commit" in r.stderr, r.stderr
    assert r.stderr.count("engineer exited 0 but added no commit") == 2, (
        f"expected 2 no-commit bounces before the cap: {r.stderr[-2000:]}")
    assert "bounce limit exceeded" in r.stderr, r.stderr
    assert "safety valve" not in r.stderr.lower(), r.stderr[-2000:]
    assert h.ticket_at("in-review") is None, (
        "ticket must not reach in-review without a commit")
    assert h.ticket_at("backlog") is not None, (
        "the bounce cap must defer the ticket to backlog")


def test_round_files_are_emitted(tmp_path):
    """Item 13: the dashboard round panel reads rounds/current-round.json
    and rounds/history/; nothing wrote those files since the round-runner
    was retired, so the panel showed all zeros for a live company. The
    lifecycle must emit round data: an entry per agent spawn, and the
    round archived with the sprint."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)
    r = h.run(timeout=240)
    assert r.returncode == 0, r.stderr
    hist = h.project / ".company" / "rounds" / "history"
    files = list(hist.glob("*.json"))
    assert files, "no archived round file in rounds/history/"
    d = json.loads(files[-1].read_text())
    assert d["source"] == "sprint-lifecycle"
    assert d.get("started_at") and d.get("ended_at")
    kinds = {e["kind"] for e in d["entries"]}
    assert "plan-ceo" in kinds, sorted(kinds)
    assert "tdd-green" in kinds, sorted(kinds)
    running = [e for e in d["entries"] if e["status"] == "running"]
    assert not running, [e["id"] for e in running]


def test_round_entries_record_success_not_failure(tmp_path):
    """2026-11-06 field run: EVERY entry in rounds/current-round.json was
    status 'failed' — including the CEO plan and two VP plans that had
    completed cleanly (cycles.jsonl said done/exit 0). The close-out test
    compared the LITERAL string "EC" instead of the variable:
        round_entry ... "$([ "EC" -eq 0 ] && echo done || echo failed)"
    which is always false (and spammed '[: EC: integer expected'). With a
    stub that exits 0 for every spawn, no entry may ever read 'failed'."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)
    r = h.run(timeout=240)
    assert r.returncode == 0, r.stderr
    hist = h.project / ".company" / "rounds" / "history"
    files = list(hist.glob("*.json"))
    assert files, "no archived round file in rounds/history/"
    d = json.loads(files[-1].read_text())
    closed = [e for e in d["entries"] if e["status"] != "running"]
    assert closed, "no closed round entries at all"
    failed = [e for e in closed if e["status"] == "failed"]
    assert not failed, (f"exit-0 spawns marked failed: "
                        f"{[(e['id'], e['kind']) for e in failed]}")
    ceo = [e for e in closed if e["kind"] == "plan-ceo"]
    assert ceo and all(e["status"] == "done" for e in ceo), ceo


def test_vp_review_entries_join_the_round_log(tmp_path):
    """F8 (overnight run 2026-12-12): the first round archived with ZERO
    vp-review entries — the review spawns never touched the round log, so
    the dashboard's Rounds panel could not show the sprint's review turns
    at all. Every vp-review spawn must bracket the round log with a
    running entry and close it done/failed, exactly like the planning and
    ticket stages."""
    h = LifecycleHarness(tmp_path, mode="noop")
    _seed_ticket(h)
    r = h.run(timeout=240)
    assert r.returncode == 0, r.stderr
    hist = h.project / ".company" / "rounds" / "history"
    files = list(hist.glob("*.json"))
    assert files, "no archived round file in rounds/history/"
    d = json.loads(files[-1].read_text())
    kinds = {e["kind"] for e in d["entries"]}
    assert "vp-review" in kinds, (
        f"vp-review block emitted no round entries; kinds={sorted(kinds)}")
    vp = [e for e in d["entries"] if e["kind"] == "vp-review"]
    # the noop stub exits 0 for every spawn — nothing may read running/failed
    bad = [(e["id"], e["status"]) for e in vp if e["status"] != "done"]
    assert not bad, f"vp-review entries not closed done: {bad}"
    assert all(e.get("ended_at") for e in vp), vp


class TestHardlinkBaseContract:
    """T2 (0.13) — the hardlink base is safe BY CONSTRUCTION.

    A hardlink shares its inode with the repo's own file: an in-place
    write through it corrupts the base AND the repo. The design therefore
    (a) copies the WRITE_TARGET_DENYLIST entries as real files and (b)
    pins that denylist against the module's source — any new path the
    test module touches under the per-test lib copy must join the
    denylist or this guard fails (a new write target can never sneak a
    shared inode past the test). The behavioral test proves the stub
    rewrite lands in the per-test copy and nowhere else.
    """

    #: Every Path chain in the module source that starts at the harness
    #: hive copy and descends under its lib/ dir; capture the components
    #: after the "lib" one. (The pattern literal lives here, not in any
    #: prose, so this class cannot trip its own scan.)
    _CHAIN = re.compile(r'self\.hive\s*/\s*"lib"\s*((?:/\s*"[^"]+")*)')

    def _chains(self):
        src = Path(__file__).read_text()
        out = []
        for m in self._CHAIN.finditer(src):
            parts = re.findall(r'"([^"]+)"', m.group(1))
            if parts:
                out.append("/".join(parts))
        return out

    def test_denylist_entries_exist_in_the_repo(self):
        for entry in WRITE_TARGET_DENYLIST:
            assert (INSTALL_DIR / entry).is_file(), (
                f"WRITE_TARGET_DENYLIST names a path that is not a file "
                f"in the repo: {entry}")

    def test_every_hive_lib_path_touch_is_denylisted(self):
        """Every 2+-component path the module builds under the per-test
        lib copy is a denylist entry (or a prefix of one). A new touch —
        read or write — fails here until it joins WRITE_TARGET_DENYLIST,
        so a new in-place write target can never ride a shared inode."""
        bad = []
        for chain in self._chains():
            full = "lib/" + chain
            if not any(full == d or full.startswith(d.rsplit("/", 1)[0] + "/")
                       or d == full or d.startswith(full + "/")
                       for d in WRITE_TARGET_DENYLIST):
                bad.append(full)
        assert not bad, (
            "paths touched under the per-test lib copy are not in "
            "WRITE_TARGET_DENYLIST — add them (a new in-place write "
            f"target must be a real copy, never a shared inode): {bad}")

    def test_stub_rewrite_does_not_corrupt_the_shared_base(self, tmp_path,
                                                           _t2_lib_base):
        """The stub rewrite lands in the per-test copy only: the base
        (hardlinked to the repo's own file — same inode) never carries
        the stub after a harness build, and the per-test copy does.

        The oracle is 'not the stub', not 'equals git HEAD': the base
        IS the repo's working-tree file, which legitimately carries
        uncommitted edits (the HEAD comparison went red on the T3
        stream-fix edit before its commit). The stub text never exists
        in the repo, so any propagation of the stub write through the
        shared inode turns the base into the stub and fails here."""
        h = LifecycleHarness(tmp_path)
        stub_bytes = STUB_AGENT_SPAWN.encode()
        base_file = _t2_lib_base / "core" / "agent-spawn.sh"
        assert base_file.read_bytes() != stub_bytes, (
            "the base's agent-spawn.sh IS the test stub — a write went "
            "through a shared inode into the base (and the repo)")
        stubbed = (h.hive / "lib" / "core" / "agent-spawn.sh").read_bytes()
        assert stubbed == stub_bytes, (
            "the per-test copy was not stubbed — the denylist copy of "
            "agent-spawn.sh is missing (the stub write would then hit "
            "the shared inode)")


# ── G4: stranded in-progress tickets (overnight run 2026-12-12) ──────

def test_in_progress_zero_bounce_ticket_is_re_picked(tmp_path):
    """G4 (the overnight run stranded two tickets in in-progress with
    bounce_count=0 — one interrupted by a halt, one bounced by a failed
    engineer spawn — while the sprint advanced past them): the old
    priority-2 picker read head -1 per dept and required bounce_count >
    0, so a zero-count in-progress ticket was invisible forever. The
    picker now takes ANY in-progress ticket — the runner is serial, so
    in-progress at pick time is always stale state that must be
    re-processed."""
    h = LifecycleHarness(tmp_path, mode="noop")
    ip_dir = (h.project / ".company" / "departments" / DEPT / "tickets"
              / "in-progress")
    ip_dir.mkdir(parents=True, exist_ok=True)
    (ip_dir / f"{TICKET}.json").write_text(_ticket_json("in-progress"))

    r = h.run()

    # The ticket was picked and processed (spawns happened), then left
    # in-progress by the bounce/safety-valve machinery — never stranded.
    assert "ticket=" + TICKET in h.spawn_log.read_text(), (
        "the zero-bounce in-progress ticket was never picked\n"
        f"stderr: {r.stderr[-600:]}")
    assert h.ticket_at("in-progress") is None, (
        "ticket stranded in in-progress — the picker did not re-pick it")
    assert h.ticket_at("backlog") is not None, (
        "deferred ticket not in backlog\n"
        f"stderr: {r.stderr[-600:]}")


def test_zero_bounce_first_ticket_does_not_mask_bounced_sibling(tmp_path):
    """G4: the old picker's head -1 + bounce_count>0 test also made a
    zero-count FIRST ticket mask bounced siblings in the same department
    (the department was skipped entirely). The picker now scans every
    in-progress ticket in sort order."""
    h = LifecycleHarness(tmp_path, mode="noop")
    ip_dir = (h.project / ".company" / "departments" / DEPT / "tickets"
              / "in-progress")
    ip_dir.mkdir(parents=True, exist_ok=True)
    (ip_dir / "TICK-1.json").write_text(_ticket_json("in-progress"))
    second = json.loads(_ticket_json("in-progress"))
    second["id"] = "TICK-2"
    second["bounce_count"] = 2
    (ip_dir / "TICK-2.json").write_text(json.dumps(second, indent=2))

    r = h.run()

    # TICK-1 sorts first with bc=0 — the old picker skipped the whole
    # department on it and never saw the bounced TICK-2 behind it. Now
    # the first in-progress ticket is picked and processed.
    assert "ticket=TICK-1" in h.spawn_log.read_text(), (
        "the department was still skipped — the head -1 / bounce_count>0 "
        f"masking is not fixed\nstderr: {r.stderr[-600:]}")


def test_engineer_crash_counts_toward_the_bounce_cap(tmp_path):
    """G4: the engineer-failure bounce (spawn exit != 0) never
    incremented bounce_count, so a persistently failing engineer never
    reached the per-ticket cap — the increment was always meant to feed
    it (the verifier-crash path and the item-7 no-commit bounce both
    do). With a cap of 2 the second failure bounces the ticket to
    backlog with the engineer-crash reason."""
    h = LifecycleHarness(tmp_path, mode="fail-engineer",
                         with_code_branch=True)
    ticket_file = (h.project / ".company" / "departments" / DEPT / "tickets"
                   / "sprint-current" / f"{TICKET}.json")
    ticket_file.write_text(_ticket_json("sprint-current"))

    r = h.run(extra_env={"HIVE_MAX_VERIFICATION_BOUNCES": "2",
                         "HIVE_MAX_LOOP_ITERATIONS": "10"})

    # The failing engineer is re-picked and bounces on every pass...
    assert r.stderr.count("engineer failed (exit=") >= 2, (
        "engineer crash was not re-processed\n"
        f"stderr: {r.stderr[-600:]}")
    # ...and the counted failures reach the cap with their own reason.
    assert "bounce limit exceeded" in r.stderr \
        and "engineer-crash" in r.stderr, (
        "the engineer-failure bounce did not count toward the cap\n"
        f"stderr: {r.stderr[-800:]}")
    assert h.ticket_at("backlog") is not None, (
        "capped ticket not deferred to backlog\n"
        f"stderr: {r.stderr[-600:]}")


def test_ceo_spawn_failure_with_complete_direction_says_so(tmp_path):
    """Regression (2026-12-13 field run, fresh company on hive-test): the
    CEO spawn exited 1 on a FALSE sandbox-violation verdict AFTER writing
    and stamping a valid direction file. The runner logged "CEO plan
    failed (exit=1), continuing without direction" — factually wrong (the
    direction existed and every VP planned from it) and it buried the
    real story. When the spawn exits non-zero but the direction file is
    complete, the log must say so; the round entry stays failed (the exit
    code is a fact) and the sprint proceeds with the direction."""
    h = LifecycleHarness(tmp_path, mode="ceo-fail-with-direction")
    # No tickets in this fixture, so the runner reaches its by-design IDLE
    # state (polls forever, no exit) right after the ceo-plan verdict —
    # the verdict is already on the log by then, so a bounded run that
    # times out still carries the lines under test.
    try:
        r = h.run(timeout=30)
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
    assert "continuing without direction" not in out, out[-800:]
    assert "direction file is complete" in out, out[-800:]


def test_every_agent_spawn_site_exports_hive_agent_log():
    """Static guard (H1 companion): every agent-spawn.sh invocation in
    sprint-lifecycle.sh appends the spawn's stdout to a .company log
    (logs/ceo.log, logs/vp-<dept>.log, releases/…-verify.log, …) and must
    pass HIVE_AGENT_LOG so the harness excludes that runner-side append
    from its before/after .company mutation diff. Without it the append
    races the snapshot window and is blamed on the agent's command — the
    2026-12-13 false sandbox-violation that failed a complete CEO plan.
    A new spawn site added without the export fails this guard."""
    text = (INSTALL_DIR / "lib" / "tools" / "sprint-lifecycle.sh").read_text()
    n_spawn = text.count("lib/core/agent-spawn.sh")
    n_export = text.count("HIVE_AGENT_LOG=")
    assert n_spawn >= 9, f"expected >=9 spawn sites, found {n_spawn}"
    assert n_spawn == n_export, (
        f"{n_spawn} agent-spawn.sh sites but {n_export} HIVE_AGENT_LOG "
        "exports — a spawn site appends to a .company log the harness "
        "would blame on the agent's own command"
    )
