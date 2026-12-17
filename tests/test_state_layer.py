"""G1 — one state layer for .company/ (RELEASE_GOALS 0.10.0).

Covers:
  * the state layer itself (atomic write, per-file lock, schema
    validation — a violating write fails loudly and nothing malformed
    lands on disk),
  * the ticket accessors (create/move/approve/bounce) — the same code
    path the ticket scripts, the MCP tools, and the lifecycle use,
  * the round activity log: a concurrency test proves a racing writer
    loses no entry and the file carries ONE schema,
  * a grep test: no bash script (or embedded python heredoc) in lib/
    writes a .company/ JSON file outside the state layer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB = REPO_ROOT / "lib"
sys.path.insert(0, str(LIB))

# The shared clock normalization lives in conftest (R1/0.11 xdist worker
# contract): two move paths run a few ms apart, so state comparison goes
# through normalize_clock — never a hand-rolled per-module copy.
sys.path.insert(0, str(REPO_ROOT / "tests"))
from conftest import normalize_clock  # noqa: E402


def run_state(*args: str, company_dir: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "COMPANY_DIR": str(company_dir), "PYTHONPATH": str(LIB)}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "hive_state", *args],
        capture_output=True, text=True, timeout=60, env=env,
    )


def parse(result: subprocess.CompletedProcess) -> dict:
    s = result.stdout.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        i = s.find("{")
        if i >= 0:
            return json.loads(s[i:])
    raise AssertionError(f"no JSON in output: {result.stdout!r} stderr={result.stderr!r}")


@pytest.fixture
def company(tmp_path: Path) -> Path:
    """A minimal .company/ workspace."""
    c = tmp_path / ".company"
    (c / "departments" / "backend" / "tickets").mkdir(parents=True)
    (c / "sprints").mkdir()
    (c / "manifest.json").write_text(json.dumps(
        {"project_name": "T", "cycle_count": 0, "updated_at": "2026-01-01T00:00:00Z"}))
    (c / "sprints" / "current.json").write_text(json.dumps(
        {"sprint_id": "S-001", "stage": "ceo-plan"}))
    return c


# ── core primitives ────────────────────────────────────────────────

class TestStateLayerCore:
    def test_atomic_write_and_read(self, company):
        from hive_state.core import atomic_write, read_json

        atomic_write("manifest.json", {**json.loads((company / "manifest.json").read_text()),
                                       "project_name": "Renamed"}, company)
        assert read_json("manifest.json", company)["project_name"] == "Renamed"

    def test_schema_violation_fails_loudly_and_leaves_file_untouched(self, company):
        """A schema-violating write must fail loudly; nothing malformed
        lands on disk (G1 done-when #4)."""
        from hive_state.core import SchemaViolation, atomic_write

        # seed a valid ticket
        dept_dir = company / "departments" / "backend" / "tickets"
        (dept_dir / "backlog").mkdir(parents=True, exist_ok=True)
        valid = {
            "id": "BACKEND-0001", "type": "bug", "title": "t", "priority": "high",
            "status": "backlog", "created_at": "2026-01-01T00:00:00Z",
        }
        atomic_write("departments/backend/tickets/backlog/BACKEND-0001.json", valid, company)
        before = (dept_dir / "backlog" / "BACKEND-0001.json").read_bytes()

        # status field disagrees with its directory → violation
        bad = dict(valid, status="in-review")
        with pytest.raises(SchemaViolation):
            atomic_write("departments/backend/tickets/backlog/BACKEND-0001.json", bad, company)
        assert (dept_dir / "backlog" / "BACKEND-0001.json").read_bytes() == before

        # unknown type → violation, file untouched
        bad2 = dict(valid, type="not-a-type")
        with pytest.raises(SchemaViolation):
            atomic_write("departments/backend/tickets/backlog/BACKEND-0001.json", bad2, company)
        assert (dept_dir / "backlog" / "BACKEND-0001.json").read_bytes() == before

    def test_schema_violation_via_cli_exit_code(self, company):
        r = run_state("write", "departments/backend/tickets/backlog/BAD-0001.json",
                      "--json", json.dumps({"id": "BAD-0001", "type": "bogus", "title": "t",
                                            "priority": "high", "status": "backlog",
                                            "created_at": "2026-01-01T00:00:00Z"}),
                      company_dir=company)
        assert r.returncode == 4, r.stderr
        assert parse(r)["ok"] is False
        assert not (company / "departments" / "backend" / "tickets" / "backlog" / "BAD-0001.json").exists()

    def test_lock_blocks_a_second_writer(self, company):
        """Per-file flock: a second thread must wait, not clobber.

        (Same-thread re-acquisition is deliberately a no-op — accessors
        compose; cross-thread contention is what the lock guards.)
        """
        import threading
        from hive_state.core import CompanyError, locked

        rel = "sprints/current.json"
        got = threading.Event()

        def hold_then_release():
            with locked(company, rel):
                got.set()
                time.sleep(1.5)

        t = threading.Thread(target=hold_then_release)
        t.start()
        assert got.wait(5)
        try:
            locked(company, rel, timeout=0.5).__enter__()
            raised = False
        except CompanyError:
            raised = True
        finally:
            t.join()
        assert raised, "second writer should have timed out, not clobbered"


# ── ticket accessors (the shared code path) ────────────────────────

class TestTicketAccessors:
    def test_full_ticket_lifecycle_via_state_layer(self, company):
        """create → sprint-current → in-progress → in-review → approve
        (done) — the lifecycle still passes through the state layer."""
        r = run_state("ticket-create", "--dept", "backend", "--type", "feature",
                      "--priority", "high", "--title", "Add rate limiting",
                      "--desc", "rate limit middleware", "--created-by", "ceo",
                      "--source", "sprint-planning", company_dir=company)
        assert r.returncode == 0, r.stderr
        result = parse(r)
        tid = result["ticket_id"]
        assert re.fullmatch(r"BACKEND-\d{4}", tid)

        t = json.loads((company / "departments" / "backend" / "tickets" / "backlog" / f"{tid}.json").read_text())
        assert t["status"] == "backlog" and t["title"] == "Add rate limiting"

        for st in ("sprint-current", "in-progress"):
            r = run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                          "--status", st, company_dir=company,
                          env_extra={"HIVE_SCRIPTED_MOVE": "1"})
            assert r.returncode == 0, r.stderr

        # claim sets the assignee (in-review requires one)
        r = run_state("ticket-claim", "--dept", "backend", "--ticket", tid,
                      "--role", "IC-Engineer", "--agent-id", "ic-1",
                      "--agent-name", "IC-Engineer (backend)", company_dir=company)
        assert r.returncode == 0, r.stderr

        r = run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                      "--status", "in-review", company_dir=company,
                      env_extra={"HIVE_SCRIPTED_MOVE": "1"})
        assert r.returncode == 0, r.stderr

        # pass the deterministic gates, then approve (atomic)
        tfile = company / "departments" / "backend" / "tickets" / "in-review" / f"{tid}.json"
        t = json.loads(tfile.read_text())
        t["gates_passed"] = True
        tfile.write_text(json.dumps(t, indent=2))

        r = run_state("ticket-approve", "--dept", "backend", "--ticket", tid,
                      "--verifier", "Verification-IC",
                      "--rationale", "Verified logic, edge cases, and contract compliance end to end.",
                      company_dir=company)
        assert r.returncode == 0, r.stderr
        assert (company / "departments" / "backend" / "tickets" / "done" / f"{tid}.json").exists()
        done = json.loads((company / "departments" / "backend" / "tickets" / "done" / f"{tid}.json").read_text())
        assert done["verified_by"] == "Verification-IC"
        assert done["resolution"]["status"] == "implemented"

    def test_move_denied_exit_code_3(self, company):
        """Role policy: an unscripted agent move is denied with exit 3."""
        r = run_state("ticket-create", "--dept", "backend", "--type", "bug",
                      "--priority", "low", "--title", "t1", "--desc", "d",
                      company_dir=company)
        tid = parse(r)["ticket_id"]
        r = run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                      "--status", "in-progress", company_dir=company,
                      env_extra={"HIVE_ROLE": "IC"})
        assert r.returncode == 3
        assert parse(r)["ok"] is False

    def test_ticket_not_found_exit_code_5(self, company):
        r = run_state("ticket-move", "--dept", "backend", "--ticket", "BACKEND-9999",
                      "--status", "in-progress", company_dir=company)
        assert r.returncode == 5
        assert parse(r)["ok"] is False

    def test_done_move_requires_verification_gate(self, company):
        r = run_state("ticket-create", "--dept", "backend", "--type", "bug",
                      "--priority", "low", "--title", "t2", "--desc", "d",
                      company_dir=company)
        tid = parse(r)["ticket_id"]
        env = {"HIVE_SCRIPTED_MOVE": "1"}
        for st in ("sprint-current", "in-progress", "in-review"):
            r = run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                          "--status", st, company_dir=company, env_extra=env)
            assert r.returncode == 0, r.stderr
        # no gates_passed / verified_by → done is denied even scripted? No:
        # scripted moves bypass the gate (system safety valves). Use an
        # unscripted VP-style actor instead.
        r = run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                      "--status", "done", "--reason", "implemented",
                      company_dir=company, env_extra={"HIVE_ROLE": "Verification-IC"})
        assert r.returncode == 3, r.stderr
        assert "gates" in parse(r)["error"].lower()

    def test_concurrent_ticket_moves_keep_all_comments(self, company):
        """Two racing writers (move + comment) on one ticket: the file
        must end valid with BOTH side effects — no lost update."""
        r = run_state("ticket-create", "--dept", "backend", "--type", "bug",
                      "--priority", "low", "--title", "race", "--desc", "d",
                      company_dir=company)
        tid = parse(r)["ticket_id"]
        env = {"HIVE_SCRIPTED_MOVE": "1"}
        run_state("ticket-move", "--dept", "backend", "--ticket", tid,
                  "--status", "sprint-current", company_dir=company, env_extra=env)

        def writer():
            return run_state("ticket-comment", "--dept", "backend", "--ticket", tid,
                             "--author", "A", "--text", "racing comment",
                             company_dir=company)

        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(writer) for _ in range(4)]
            for f in futs:
                assert f.result().returncode == 0

        tfile = company / "departments" / "backend" / "tickets" / "sprint-current" / f"{tid}.json"
        t = json.loads(tfile.read_text())  # valid JSON, not torn
        bodies = [c["body"] for c in t["comments"]]
        assert bodies.count("racing comment") == 4



class TestSharedMoveAccessor:
    """G2: one mutation API. The lifecycle's scripted move and the MCP
    tool's move must reach the SAME code path — ticket-move.sh over the
    G1 state layer — and a move made by each path must be
    indistinguishable in the ticket file it produces."""

    def _company_with_backlog_ticket(self, tmp_path, label):
        company = tmp_path / label
        tdir = company / "departments" / "backend" / "tickets"
        (tdir / "backlog").mkdir(parents=True)
        (tdir / "in-progress").mkdir()
        (company / "counters").mkdir()
        (company / "counters" / "BACKEND.json").write_text('{"next_id": 2}')
        tid = "BACKEND-0001"
        (tdir / "backlog" / f"{tid}.json").write_text(json.dumps({
            "id": tid, "title": "t", "type": "feature", "priority": "high",
            "status": "backlog", "dept": "backend", "assignee": "",
            "bounce_count": 0, "comments": [],
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }))
        return company, tid

    @classmethod
    def _ticket_state(cls, company, tid):
        # Wall-clock normalization via the shared conftest helper: the two
        # moves run a few ms apart and cross a second boundary on ~5% of
        # runs — the contract is identical MOVE PATHS, not identical
        # instants.
        for d in ("backlog", "sprint-current", "in-progress", "in-review",
                  "done", "archive"):
            f = company / "departments" / "backend" / "tickets" / d / f"{tid}.json"
            if f.is_file():
                return d, normalize_clock(json.loads(f.read_text()))
        return None, None

    def test_both_paths_name_the_same_move_script(self):
        """Static guard: the lifecycle's scripted_move and the MCP
        ticket_move tool must both route through ticket-move.sh."""
        life = (LIB / "tools" / "sprint-lifecycle.sh").read_text()
        assert 'ticket-move.sh' in life, \
            "lifecycle no longer calls ticket-move.sh (G2: one mutation API)"
        mcp = (LIB / "hive_mcp" / "tools" / "tickets.py").read_text()
        assert "ticket-move" in mcp, \
            "MCP ticket tools no longer route through ticket-move.sh"

    def test_lifecycle_and_mcp_moves_are_indistinguishable(self, tmp_path):
        # Same ticket, same move, two caller identities: the MCP tool's
        # role-based path and the lifecycle's scripted path.
        a, tid = self._company_with_backlog_ticket(tmp_path, "a")
        env_mcp = {**os.environ, "COMPANY_DIR": str(a),
                   "HIVE_ROLE": "Verification-IC", "HIVE_AGENT": "verifier"}
        r = subprocess.run(
            [str(LIB / "tools" / "ticket-move.sh"), "backend", tid,
             "in-progress", "shared move", "sprint-lifecycle"],
            capture_output=True, text=True, timeout=30, env=env_mcp)
        assert r.returncode == 0, r.stderr
        dir_a, state_a = self._ticket_state(a, tid)
        assert dir_a == "in-progress"

        b, tid2 = self._company_with_backlog_ticket(tmp_path, "b")
        env_lifecycle = {**os.environ, "COMPANY_DIR": str(b),
                         "HIVE_SCRIPTED_MOVE": "1", "HIVE_ROLE": "System",
                         "HIVE_AGENT": "sprint-lifecycle"}
        r = subprocess.run(
            [str(LIB / "tools" / "ticket-move.sh"), "backend", tid2,
             "in-progress", "shared move", "sprint-lifecycle"],
            capture_output=True, text=True, timeout=30, env=env_lifecycle)
        assert r.returncode == 0, r.stderr
        dir_b, state_b = self._ticket_state(b, tid2)
        assert dir_b == "in-progress"

        assert dir_a == dir_b, "paths landed the ticket in different dirs"
        assert state_a == state_b, (
            "shared accessor drift: the two move paths produced different "
            f"ticket files: {state_a!r} vs {state_b!r}")




class TestConfigLayer:
    """G5: one config reader. No awk/sed TOML parsing in lib/tools; the
    Python hive_config module is the sole parser and precedence owner,
    and bash reads config through config-get.sh only."""

    def test_no_awk_or_sed_toml_parsing_in_tools(self):
        hits = []
        for f in sorted((LIB / "tools").glob("*.sh")):
            for lineno, line in enumerate(f.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if "config" in line and re.search(r"\b(awk|sed)\b", line):
                    hits.append(f"{f.name}:{lineno}: {line.strip()}")
        assert not hits, (
            "awk/sed config parsing found in lib/tools/ (must go through "
            "config-get.sh / hive_config):\n" + "\n".join(hits))

    def test_config_get_sh_reads_the_chain(self, tmp_path, monkeypatch):
        user = tmp_path / "user.toml"
        user.write_text('[llm]\nbase_url = "http://user:1/v1"\n')
        r = subprocess.run(
            ["bash", str(LIB / "tools" / "config-get.sh"), "llm", "base_url"],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HIVE_CONFIG": str(user)})
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "http://user:1/v1"

    def test_config_get_sh_falls_back_to_defaults(self, tmp_path, monkeypatch):
        # HIVE_CONFIG with no [release] section -> defaults file answers.
        user = tmp_path / "user.toml"
        user.write_text("[llm]\nbase_url = \"http://u/v1\"\n")
        r = subprocess.run(
            ["bash", str(LIB / "tools" / "config-get.sh"),
             "release", "publisher_script"],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HIVE_CONFIG": str(user)})
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == ""  # defaults carry an empty string

    # T4 (0.15): test_fallback_parser_is_tomli_not_toml retires with
    # the surface — the tomli/toml fallback chain in hive_config is
    # gone (stdlib tomllib is the only parser under the 3.11 floor).
    # The static successor: tests/test_integration.py::TestNoTomliInLib
    # pins the ABSENCE of `import tomli` under lib/.

    def test_key_set_via_cli_visible_to_harness_and_lifecycle(self, tmp_path):
        """A key set via `hive config set` must be visible to BOTH the
        harness path (llm_providers) and the lifecycle path
        (config-get.sh) with no per-consumer code change."""
        cfg = tmp_path / "cfg.toml"
        env = {**os.environ, "HIVE_CONFIG": str(cfg)}
        out = cfg.parent / "out.txt"
        # harness path
        r = subprocess.run(
            [sys.executable, "-c",
             "import sys, pathlib; _r = pathlib.Path('lib').resolve(); sys.path.insert(0, str(_r)); sys.path.insert(0, str(_r / 'core'));"
             "import llm_providers as lp; print(lp.load_config().get('llm',{}).get('base_url',''))"],
            capture_output=True, text=True, timeout=30, env=env,
            cwd=str(Path(__file__).resolve().parent.parent))
        assert r.returncode == 0, r.stderr
        before = r.stdout.strip()

        # set the key through the CLI
        r = subprocess.run(
            ["python3", "-m", "hive_cli.main", "config", "set",
             "llm.base_url", "http://new-endpoint:9/v1"],
            capture_output=True, text=True, timeout=30,
            env={**env, "PYTHONPATH": str(Path(__file__).resolve().
                                           parent.parent / "lib")})
        assert r.returncode == 0, r.stderr + r.stdout

        # harness path sees it
        r = subprocess.run(
            [sys.executable, "-c",
             "import sys, pathlib; _r = pathlib.Path('lib').resolve(); sys.path.insert(0, str(_r)); sys.path.insert(0, str(_r / 'core'));"
             "import llm_providers as lp; print(lp.load_config().get('llm',{}).get('base_url',''))"],
            capture_output=True, text=True, timeout=30, env=env,
             cwd=str(Path(__file__).resolve().parent.parent))
        assert r.stdout.strip() == "http://new-endpoint:9/v1", r.stdout

        # lifecycle path sees the SAME value
        r = subprocess.run(
            ["bash", str(LIB / "tools" / "config-get.sh"), "llm", "base_url"],
            capture_output=True, text=True, timeout=30, env=env)
        assert r.stdout.strip() == "http://new-endpoint:9/v1", r.stdout

    def test_hive_config_redirect_honored_by_every_consumer(self, tmp_path):
        cfg = tmp_path / "redirect.toml"
        cfg.write_text('[release]\npublisher_script = "/x/pub.sh"\n')
        env = {**os.environ, "HIVE_CONFIG": str(cfg)}
        # bash consumer
        r = subprocess.run(
            ["bash", str(LIB / "tools" / "config-get.sh"),
             "release", "publisher_script"],
            capture_output=True, text=True, timeout=30, env=env)
        assert r.stdout.strip() == "/x/pub.sh"
        # python consumers agree
        r = subprocess.run(
            [sys.executable, "-c",
             "import sys, os, pathlib; _r = pathlib.Path('lib').resolve(); sys.path.insert(0, str(_r)); sys.path.insert(0, str(_r / 'core'));"
             "import hive_config, llm_providers as lp;"
             "a = hive_config.load_config(); b = lp.load_config(); "
             "assert a == b, (a, b); "
             "print(a['release']['publisher_script'])"],
            capture_output=True, text=True, timeout=30, env=env,
            cwd=str(Path(__file__).resolve().parent.parent))
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "/x/pub.sh"



# ── round activity log ─────────────────────────────────────────────

class TestRoundActivityLog:
    def test_round_entry_race_loses_no_entry_one_schema(self, company):
        """G1 concurrency test: lifecycle round-entry racing on the same
        round loses no entry and produces one schema."""
        import concurrent.futures

        def append(i):
            return run_state("round-append", "--stage", "tdd-red",
                             "--agent", f"ic-{i}", "--dept", "backend",
                             "--role", "IC", "--ticket", f"BACKEND-{i:04d}",
                             "--status", "running", company_dir=company)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(append, i) for i in range(8)]
            results = [f.result() for f in futs]
        assert all(r.returncode == 0 for r in results), [r.stderr for r in results]

        data = json.loads((company / "rounds" / "current-round.json").read_text())
        assert data["source"] == "sprint-lifecycle"
        assert len(data["entries"]) == 8  # no lost updates
        ids = [e["id"] for e in data["entries"]]
        assert len(set(ids)) == 8
        required = {"id", "agent", "dept", "role", "kind", "ticket",
                    "status", "queued_at", "started_at"}
        for e in data["entries"]:
            assert required <= set(e), f"entry missing fields: {e}"

    def test_completion_flips_running_entry_in_place(self, company):
        run_state("round-append", "--stage", "verify", "--agent", "v", "--dept", "backend",
                  "--role", "Verification-IC", "--ticket", "BACKEND-0001",
                  "--status", "running", company_dir=company)
        r = run_state("round-append", "--stage", "verify", "--agent", "v", "--dept", "backend",
                      "--role", "Verification-IC", "--ticket", "BACKEND-0001",
                      "--status", "done", company_dir=company)
        assert r.returncode == 0
        data = json.loads((company / "rounds" / "current-round.json").read_text())
        assert len(data["entries"]) == 1
        assert data["entries"][0]["status"] == "done"
        assert data["entries"][0]["ended_at"]


class TestRoundArchiveNaming:
    """F3 (overnight run 2026-12-12): the archive was the FIXED
    "current-round.json" — every sprint's archive OVERWROTE the previous
    one, and the dashboard's /api/rounds/<rid> detail (which reads
    history/<rid>.json) answered "Round not found" for every id the
    Rounds panel listed. The archive is now named by the round's own id."""

    @staticmethod
    def _append(company, stage="tdd-red", agent="ic-tester"):
        r = run_state("round-append", "--stage", stage, "--agent", agent,
                      "--dept", "backend", "--role", "IC",
                      "--ticket", "BACKEND-0001", "--status", "running",
                      company_dir=company)
        assert r.returncode == 0, r.stderr

    def test_archive_named_by_round_id(self, company):
        """The archived file carries the round's own id, the live file is
        gone, and the archive is stamped closed."""
        self._append(company)
        r = run_state("round-archive", company_dir=company)
        assert r.returncode == 0, r.stderr
        hist = company / "rounds" / "history"
        # the company fixture's sprint_id is S-001
        assert (hist / "S-001.json").is_file(), sorted(
            p.name for p in hist.glob("*")) if hist.is_dir() else "no history dir"
        assert not (company / "rounds" / "current-round.json").exists(), \
            "the live round file must move to history, not be copied"
        d = json.loads((hist / "S-001.json").read_text())
        assert d["round_id"] == "S-001"
        assert d["ended_at"], "archive must be stamped closed"
        assert d["entries"][0]["status"] == "running"  # untouched content

    def test_two_archives_do_not_overwrite(self, company):
        """The overnight-run bug: sprint 2's archive replaced sprint 1's.
        Both must survive side by side."""
        self._append(company, stage="plan-ceo", agent="ceo")
        r = run_state("round-archive", company_dir=company)
        assert r.returncode == 0, r.stderr
        # next sprint: a new round id, a new round file
        cur = company / "sprints" / "current.json"
        st = json.loads(cur.read_text())
        st["sprint_id"] = "S-002"
        cur.write_text(json.dumps(st))
        self._append(company, stage="tdd-green", agent="ic-engineer")
        r = run_state("round-archive", company_dir=company)
        assert r.returncode == 0, r.stderr
        hist = company / "rounds" / "history"
        names = sorted(p.name for p in hist.glob("*.json"))
        assert names == ["S-001.json", "S-002.json"], names

    def test_unsafe_or_missing_round_id_falls_back_to_timestamp_name(self, company):
        """A missing or path-unsafe round_id must never reach the file
        name (the dashboard endpoint's rid charset is [A-Za-z0-9-_T]):
        fall back to round-<timestamp>.json inside history/."""
        rounds = company / "rounds"
        rounds.mkdir(exist_ok=True)
        (rounds / "current-round.json").write_text(json.dumps({
            "round_id": "../../evil", "source": "sprint-lifecycle",
            "started_at": "2026-01-01T00:00:00Z", "ended_at": None,
            "cursor": 0, "entries": []}))
        r = run_state("round-archive", company_dir=company)
        assert r.returncode == 0, r.stderr
        hist = rounds / "history"
        files = list(hist.glob("*.json"))
        assert len(files) == 1, [p.name for p in hist.glob("*")]
        name = files[0].name
        assert name.startswith("round-") and name.endswith(".json"), name
        stem = name[:-5]
        assert re.fullmatch(r"[A-Za-z0-9_-]+", stem), (
            f"fallback name {name!r} must satisfy the dashboard rid charset")
        assert not (company / "evil.json").exists() and \
            not (company.parent / "evil.json").exists(), "no path escape"

    def test_archive_without_live_round_is_false(self, company):
        """Nothing to archive → False, no history file, no crash."""
        r = run_state("round-archive", company_dir=company)
        assert r.returncode == 0, r.stderr
        hist = company / "rounds" / "history"
        assert not hist.exists() or not list(hist.glob("*.json"))


# ── write-path layering (grep test) ────────────────────────────────

# Patterns that identify a DIRECT write of a .company/ JSON file from a
# shell script (or an embedded python heredoc). After G1, every such
# mutation goes through lib/hive_state, so these must not appear.
WRITE_IDIOMS = [
    ("python os.replace", re.compile(r"os\.replace\(")),
    ("python json.dump to file", re.compile(r"json\.dump\((?![^\n]*sys\.stdout)")),
    ("tmp file creation", re.compile(r"(?:mv\s|>\s).{0,80}\.tmp\b|\b\.tmp\b.{0,80}(?:\s+mv\b|>)")),
    ("mktemp of a json file", re.compile(r"mktemp[^\n]*\.json")),
    ("redirect into a .json path", re.compile(r">\s*\"[^\"]*\.json\"")),
    ("append into a .json path", re.compile(r">>\s*\"[^\"]*\.json\"")),
    ("append into a history (jsonl) file", re.compile(r">>\s*\"\$[A-Za-z_]*[Hh]istory")),
]




# Project-local scaffolding (NOT .company/ state): init-finance-scaffold
# writes $PROJECT_ROOT/finance/*.json — finance department data that
# lives with the project, outside the company workspace. Out of G1's scope.
PROJECT_LOCAL_EXEMPT = {
    "lib/tools/init-finance-scaffold.sh",
}

# T3 (0.15): the commit-point class. These scripts commit their
# cross-process-observed state writes via tmp + rename (the single
# commit point, docs/commit-point-audit.md Class A) — the "tmp file
# creation" idiom above is exactly their pattern, so the G1 grep (which
# exists to catch a state-LAYER bypass) registers these files as the
# converted surface. A NEW direct tmp write in any OTHER lib/*.sh still
# fails the guard, as do literal .json redirects everywhere.
T3_ATOMIC_SITES = {
    "lib/tools/release-gates.sh",        # releases/<ver>-gates.json
    "lib/tools/release-verdict-write.sh",  # the release verdict file
    "lib/tools/report-write.sh",         # marketing/dept reports
    "lib/tools/test-results.sh",         # component test-results.json
    "lib/tools/research-findings.sh",    # ongoing findings
    "lib/tools/verification-gates.sh",   # component test-output.log
}


class TestCompanyWriteLayering:
    def _sh_files(self):
        return sorted(LIB.rglob("*.sh"))

    def test_no_bash_json_writes_outside_state_layer(self):
        """G1 done-when #1: no bash script or python heredoc in lib/ writes
        a .company/ JSON file outside the state layer."""
        hits = []
        for f in self._sh_files():
            rel = f.relative_to(REPO_ROOT).as_posix()
            if rel in PROJECT_LOCAL_EXEMPT:
                continue
            for lineno, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                for name, rx in WRITE_IDIOMS:
                    if rx.search(line):
                        # T3 (0.15): the tmp+rename commit pattern is
                        # the registered surface in T3_ATOMIC_SITES.
                        if (name == "tmp file creation"
                                and rel in T3_ATOMIC_SITES):
                            continue
                        hits.append(f"{f.relative_to(REPO_ROOT)}:{lineno}: {name}: {line.strip()}")
        assert not hits, "direct .company/ JSON writes found (must go through lib/hive_state):\n" + "\n".join(hits)

    def test_ticket_scripts_route_through_state_layer(self):
        """G1 done-when #2: the central ticket mutation scripts are thin
        callers of the state layer."""
        for name in ("ticket-move.sh", "ticket-create.sh", "ticket-approve.sh",
                     "ticket-bounce.sh", "ticket-claim.sh", "ticket-comment.sh"):
            text = (LIB / "tools" / name).read_text()
            assert "hive-state.sh" in text or "hive_state" in text, \
                f"{name} does not call the state layer"
            assert "json.dump(" not in text, f"{name} still writes JSON directly"
            assert "os.replace(" not in text, f"{name} still writes JSON directly"

    def test_lifecycle_round_writes_route_through_state_layer(self, company):
        """The lifecycle's round writes are the activity-log accessor: a
        round file produced by `hs round-append` is the only writer output
        (G3 will retire the competing writers)."""
        r = run_state("round-append", "--stage", "plan-ceo", "--agent", "ceo",
                      "--dept", "executive", "--role", "CEO", "--ticket", "",
                      "--status", "running", company_dir=company)
        assert r.returncode == 0
        data = json.loads((company / "rounds" / "current-round.json").read_text())
        assert data["source"] == "sprint-lifecycle"
        e = data["entries"][-1]
        assert e["kind"] == "plan-ceo" and e["status"] == "running"

class TestProviderDedup:
    """G6: one provider registry, no by-file import hacks, loud failures."""

    REPO = Path(__file__).resolve().parent.parent

    def test_no_file_based_import_hacks_in_lib(self):
        hits = []
        for f in (self.REPO / "lib").rglob("*.py"):
            if "__pycache__" in str(f):
                continue
            if "spec_from_file_location" in f.read_text(errors="replace"):
                hits.append(str(f.relative_to(self.REPO)))
        assert not hits, "by-file import hacks remain: " + ", ".join(hits)

    def test_exactly_one_providers_registry(self):
        n = 0
        for f in (self.REPO / "lib").rglob("*.py"):
            if "__pycache__" in str(f):
                continue
            n += f.read_text(errors="replace").count("PROVIDERS = {")
        assert n == 1, f"expected exactly one PROVIDERS registry, found {n}"

    def test_harness_names_missing_module_not_silent_degrade(self, tmp_path):
        import shutil as _sh
        import subprocess as _sp
        fake = tmp_path / "fakelib"
        (fake / "core").mkdir(parents=True)
        (fake / "core" / "__init__.py").write_text("")
        src = self.REPO / "lib" / "core" / "agent-harness.py"
        dst = fake / "core" / "agent-harness.py"
        _sh.copy(src, dst)
        r = _sp.run([sys.executable, str(dst), "--help"],
                    capture_output=True, text=True, timeout=30)
        assert r.returncode != 0, "harness must fail loudly, not degrade"
        assert ("llm_providers" in (r.stderr + r.stdout)
                or "mcp_http" in (r.stderr + r.stdout)), \
            f"error must name the missing module: {r.stderr[:300]}"


# ── round reconcile (ghost cleanup, field run 2026-12-17) ──────────

class TestRoundReconcile:
    """round_reconcile flips 'running' entries whose spawn is provably
    gone (a runner restart or crash orphans them — the close call never
    lands) and leaves live, fresh, or terminal entries untouched."""

    @staticmethod
    def _entries(company: Path) -> list[dict]:
        return json.loads(
            (company / "rounds" / "current-round.json").read_text())["entries"]

    @staticmethod
    def _backdate(company: Path, idx: int, hours: float) -> None:
        import datetime
        p = company / "rounds" / "current-round.json"
        d = json.loads(p.read_text())
        ts = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        d["entries"][idx]["started_at"] = ts
        d["entries"][idx]["queued_at"] = ts
        p.write_text(json.dumps(d))

    @staticmethod
    def _write_active(company: Path, spawn_id: str, ticket: str,
                      agent: str, pid: int) -> None:
        import datetime
        d = company / "logs" / "active"
        d.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.timezone.utc)
        (d / f"{spawn_id}.json").write_text(json.dumps({
            "id": spawn_id, "spawn_id": spawn_id, "stream_file": "",
            "agent": agent, "dept": "legal", "role": "IC-Admin",
            "ticket": ticket,
            "started_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "started_ts": now.timestamp(),
            "pid": pid,
        }))

    @staticmethod
    def _append_running(company: Path, ticket: str,
                        agent: str = "ic-admin") -> None:
        r = run_state("round-append", "--stage", "tdd-red", "--agent", agent,
                      "--dept", "legal", "--role", "IC-Admin",
                      "--ticket", ticket, "--status", "running",
                      company_dir=company)
        assert r.returncode == 0, r.stderr

    def test_stale_ghost_flips_to_failed(self, company):
        """The field-run shape: a 34h-old running entry, no live spawn."""
        self._append_running(company, "LEGAL-0001")
        self._backdate(company, 0, 34)
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        out = parse(r)
        assert out["ok"] is True
        assert out["reconciled"] == 1 and out["kept_running"] == 0
        e = self._entries(company)[0]
        assert e["status"] == "failed"
        assert e["ended_at"] is not None
        assert "reconciled" in (e["skip_reason"] or "")
        assert e["duration_s"] is not None and e["duration_s"] >= 33 * 3600

    def test_fresh_entry_inside_grace_is_kept(self, company):
        """A just-appended entry is inside the dispatch-race window."""
        self._append_running(company, "IT-0001")
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        assert parse(r)["reconciled"] == 0
        assert self._entries(company)[0]["status"] == "running"

    def test_live_spawn_record_keeps_entry(self, company):
        """Old entry + live active record (same ticket+agent, live pid)."""
        self._append_running(company, "IT-0002")
        self._backdate(company, 0, 34)
        self._write_active(company, "spawn-x-1", "IT-0002", "ic-admin",
                           os.getpid())
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        out = parse(r)
        assert out["reconciled"] == 0 and out["kept_running"] == 1
        assert out["live_records"] == 1
        assert self._entries(company)[0]["status"] == "running"

    def test_dead_pid_record_does_not_save_entry(self, company):
        """An active record whose pid is gone is not a liveness proof."""
        self._append_running(company, "IT-0003")
        self._backdate(company, 0, 34)
        self._write_active(company, "spawn-x-2", "IT-0003", "ic-admin", 0)
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        out = parse(r)
        assert out["reconciled"] == 1 and out["live_records"] == 0
        assert self._entries(company)[0]["status"] == "failed"

    def test_duplicate_dispatch_pairs_live_record_with_newest(self, company):
        """Three duplicate dispatches, one live spawn: the two older
        entries flip, the newest stays running (the IT-0001 x4 shape)."""
        for _ in range(3):
            self._append_running(company, "IT-0001")
        for idx, h in ((0, 34), (1, 33), (2, 32)):
            self._backdate(company, idx, h)
        self._write_active(company, "spawn-x-3", "IT-0001", "ic-admin",
                           os.getpid())
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        out = parse(r)
        assert out["reconciled"] == 2 and out["kept_running"] == 1
        es = self._entries(company)
        assert es[0]["status"] == "failed"
        assert es[1]["status"] == "failed"
        assert es[2]["status"] == "running"

    def test_terminal_entries_untouched(self, company):
        """done/failed entries are never rewritten, however old."""
        self._append_running(company, "RD-0001")
        r = run_state("round-append", "--stage", "tdd-red", "--agent",
                      "ic-admin", "--dept", "legal", "--role", "IC-Admin",
                      "--ticket", "RD-0001", "--status", "failed",
                      company_dir=company)
        assert r.returncode == 0, r.stderr
        before = self._entries(company)[0]
        self._backdate(company, 0, 100)
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        assert parse(r)["reconciled"] == 0
        after = self._entries(company)[0]
        assert after["status"] == "failed"
        assert after["skip_reason"] is None
        assert normalize_clock(after["ended_at"]) == normalize_clock(
            before["ended_at"])

    def test_idempotent_no_write_when_nothing_flips(self, company):
        """A no-op reconcile must not rewrite the file (health runs it
        every cycle)."""
        self._append_running(company, "IT-0004")
        p = company / "rounds" / "current-round.json"
        mtime_before = p.stat().st_mtime_ns
        time.sleep(0.01)
        r = run_state("round-reconcile", company_dir=company)
        assert r.returncode == 0, r.stderr
        assert parse(r)["reconciled"] == 0
        assert p.stat().st_mtime_ns == mtime_before


class TestRoundExitCode:
    def test_result_flip_records_exit_code(self, company):
        run_state("round-append", "--stage", "tdd-red", "--agent", "ic-tester",
                  "--dept", "it", "--role", "IC-Tester", "--ticket", "IT-0099",
                  "--status", "running", company_dir=company)
        r = run_state("round-append", "--stage", "tdd-red", "--agent", "ic-tester",
                      "--dept", "it", "--role", "IC-Tester", "--ticket", "IT-0099",
                      "--status", "failed", "--exit-code", "1", company_dir=company)
        assert r.returncode == 0, r.stderr
        data = json.loads((company / "rounds" / "current-round.json").read_text())
        assert len(data["entries"]) == 1  # flipped in place, not appended
        assert data["entries"][0]["status"] == "failed"
        assert data["entries"][0]["exit_code"] == 1

    def test_exit_code_defaults_null_without_flag(self, company):
        run_state("round-append", "--stage", "verify", "--agent", "verification-ic",
                  "--dept", "it", "--role", "Verification-IC", "--ticket", "IT-0098",
                  "--status", "running", company_dir=company)
        run_state("round-append", "--stage", "verify", "--agent", "verification-ic",
                  "--dept", "it", "--role", "Verification-IC", "--ticket", "IT-0098",
                  "--status", "done", company_dir=company)
        data = json.loads((company / "rounds" / "current-round.json").read_text())
        assert data["entries"][0]["exit_code"] is None
