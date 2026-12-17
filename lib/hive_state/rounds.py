"""Round activity log accessors.

``rounds/current-round.json`` is the sprint lifecycle's per-round activity
log: one entry per agent spawn, entries flipped in place when the spawn
finishes, the whole log archived with the sprint. Written by exactly one
code path: :func:`round_append` / :func:`round_archive` (the lifecycle,
via ``hs round-append`` / ``hs round-archive``). The legacy queue/promote
architecture (round-enqueue/round-promote/round-status) is retired.

File schema (read by the dashboard round panel)::

    {
      "round_id": "sprint-...", "source": "sprint-lifecycle",
      "started_at": "<ts>", "ended_at": null | "<ts>", "cursor": 0,
      "entries": [
        {"id": "<kind>-<ticket|-agent>-<n>", "agent": "ic-tester",
         "dept": "backend", "role": "IC-Tester", "kind": "tdd-red",
         "ticket": "TICK-B-0001", "log_to": "",
         "queued_by": "sprint-lifecycle", "queued_at": "<ts>",
         "status": "running|done|failed|skipped", "started_at": "<ts>",
         "ended_at": null, "spawn_id": null, "exit_code": null,
         "duration_s": null, "skip_reason": null}
      ]
    }
"""

from __future__ import annotations

import datetime
import json
import os
import re

from hive_state.core import (
    CompanyError,
    atomic_rename,
    company_root,
    locked,
    read_json,
    validate,
)

ROUND_REL = "rounds/current-round.json"
HISTORY_DIR = "rounds/history"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sprint_id(company_dir: str | None) -> str:
    st = read_json("sprints/current.json", company_dir, default={})
    sid = (st or {}).get("sprint_id")
    return str(sid) if sid else "unknown"


def round_get(company_dir: str | None = None) -> dict | None:
    return read_json(ROUND_REL, company_dir)


def _ensure(data: dict | None, company_dir: str | None) -> dict:
    if isinstance(data, dict) and isinstance(data.get("entries"), list):
        return data
    return {
        "round_id": _sprint_id(company_dir),
        "source": "sprint-lifecycle",
        "started_at": _now(),
        "ended_at": None,
        "cursor": 0,
        "entries": [],
    }


def _write(root, rel: str, data: dict) -> None:
    validate(rel, data)
    from pathlib import Path
    import json
    import os
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".hive.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def round_append(stage: str, agent: str, dept: str, role: str,
                 ticket: str, status: str,
                 company_dir: str | None = None,
                 exit_code: int | None = None) -> dict:
    """Append (or complete) one round entry; returns the entry.

    status="running" appends a new entry; done/failed/skipped flips the
    most recent still-running entry with the same kind+ticket (matching
    the pre-G1 jq search), falling back to an append so nothing is lost.
    """
    if status not in ("running", "done", "failed", "skipped"):
        raise CompanyError(f"invalid round status: {status!r}")
    root = company_root(company_dir)
    with locked(root, ROUND_REL):
        data = _ensure(read_json(ROUND_REL, company_dir), company_dir)
        entries = data["entries"]
        now = _now()
        if status == "running":
            label = ticket if ticket else agent
            entry = {
                "id": f"{stage}-{label}-{len(entries) + 1}",
                "agent": agent, "dept": dept, "role": role, "kind": stage,
                "ticket": ticket if ticket else None,
                "log_to": "", "queued_by": "sprint-lifecycle",
                "queued_at": now, "status": "running",
                "started_at": now, "ended_at": None,
                "spawn_id": None, "exit_code": None,
                "duration_s": None, "skip_reason": None,
            }
            entries.append(entry)
        else:
            idx = -1
            for i in range(len(entries) - 1, -1, -1):
                e = entries[i]
                if (e.get("kind") == stage
                        and (e.get("ticket") or "") == (ticket or "")
                        and e.get("status") == "running"):
                    idx = i
                    break
            if idx >= 0:
                entries[idx]["status"] = status
                entries[idx]["ended_at"] = now
                if exit_code is not None:
                    entries[idx]["exit_code"] = exit_code
                entry = entries[idx]
            else:
                label = ticket if ticket else agent
                entry = {
                    "id": f"{stage}-{label}-{len(entries) + 1}",
                    "agent": agent, "dept": dept, "role": role, "kind": stage,
                    "ticket": ticket if ticket else None,
                    "log_to": "", "queued_by": "sprint-lifecycle",
                    "queued_at": now, "status": status,
                    "started_at": now, "ended_at": now,
                    "spawn_id": None, "exit_code": None,
                    "duration_s": None, "skip_reason": None,
                }
                entries.append(entry)
        _write(root, ROUND_REL, data)
    return entry


def round_close(company_dir: str | None = None) -> None:
    """Stamp ended_at (idempotent no-op when no round file exists)."""
    root = company_root(company_dir)
    with locked(root, ROUND_REL):
        data = read_json(ROUND_REL, company_dir)
        if not isinstance(data, dict):
            return
        data["ended_at"] = _now()
        _write(root, ROUND_REL, data)


_RID_RE = re.compile(r"[A-Za-z0-9_-]+")


def round_archive(company_dir: str | None = None) -> bool:
    """Stamp ended_at + move the log to rounds/history/<round_id>.json.

    F3 (overnight run 2026-12-12): the archive name was the FIXED
    "current-round.json" — every sprint archive OVERWROTE the previous
    one, and the dashboard's /rounds/<rid> detail (which reads
    history/<rid>.json) could never find an archived round: "Round not
    found" for every id the Rounds panel listed. Name the archive by
    the round's own id; fall back to a timestamp when the id is
    missing or not path-safe (the id must also satisfy the dashboard
    endpoint's rid charset, so every archive stays fetchable).
    """
    root = company_root(company_dir)
    if not (root / ROUND_REL).is_file():
        return False
    round_close(company_dir)
    data = read_json(ROUND_REL, company_dir) or {}
    rid = str(data.get("round_id") or "").strip()
    if not _RID_RE.fullmatch(rid):
        rid = "round-" + _now().replace(":", "").replace("-", "")
    atomic_rename(ROUND_REL, HISTORY_DIR + "/" + rid + ".json", company_dir,
                  validate_dst=False)
    return True


ACTIVE_REL = "logs/active"
# Dispatch-race window: the lifecycle appends the running entry BEFORE
# agent-spawn.sh writes logs/active/<id>.json (worktree setup runs in
# between), so an entry younger than the grace period is never judged
# stale no matter what the active dir shows.
RECONCILE_GRACE_S = 900


def _pid_alive(pid) -> bool:
    """Liveness of an active-spawn record's pid.

    kill(pid, 0) is the portable probe: ProcessLookupError -> dead,
    PermissionError -> alive (exists, other user). A recycled pid can
    read as alive; the failure mode is then a ghost surviving one more
    cycle, never a live spawn being reaped.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _epoch(ts) -> float | None:
    """ISO 'YYYY-MM-DDTHH:MM:SSZ' -> epoch seconds; None when unparseable."""
    if not ts:
        return None
    try:
        return datetime.datetime.strptime(
            str(ts), "%Y-%m-%dT%H:%M:%SZ",
        ).replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def _live_records(root) -> list[dict]:
    """Active spawn records (logs/active/*.json) whose pid is alive,
    newest first."""
    recs: list[dict] = []
    active_dir = root / ACTIVE_REL
    try:
        files = sorted(active_dir.glob("*.json"))
    except OSError:
        return recs
    for f in files:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not _pid_alive(rec.get("pid")):
            continue
        recs.append({
            "ticket": str(rec.get("ticket") or ""),
            "agent": str(rec.get("agent") or ""),
            "epoch": _epoch(rec.get("started_at")) or 0.0,
        })
    recs.sort(key=lambda r: r["epoch"], reverse=True)
    return recs


def round_reconcile(company_dir: str | None = None,
                    grace_s: float = RECONCILE_GRACE_S) -> dict:
    """Flip 'running' entries whose spawn is provably gone.

    Ghost pattern (field run 2026-12-17, hive-test): the lifecycle
    appends a running entry, then dies or restarts before the spawn
    finishes — the done/failed close never lands, and the entry reads
    'running' on the Rounds panel forever. Nine of the ten 'running'
    entries at diagnosis were 17-34h old, every one dispatched before
    a runner restart.

    Liveness source of truth: logs/active/<spawn>.json — agent-spawn.sh
    writes ticket/agent/pid/started_ts there and removes the record on
    any trap-able exit; company-health reaps dead-pid records each
    cycle. An entry is stale when NO live record matches it and it is
    older than grace_s (the append -> spawn-file race window).

    Matching is greedy newest-entry-first on ticket+agent; a record may
    not predate its entry (a spawn always starts after the entry is
    appended). Duplicate dispatches of one ticket pair the live record
    with the NEWEST entry, leaving older duplicates eligible — exactly
    the IT-0001 tdd-green x4 shape from the field run.

    Stale entries flip to 'failed' with duration_s filled from
    started_at and a skip_reason naming the reconcile (the dashboard
    already renders both). Idempotent, and safe beside round_append:
    same per-file flock, same atomic write. Writes only when something
    flipped, so a no-op cycle never touches the file.
    """
    root = company_root(company_dir)
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = now.timestamp()
    with locked(root, ROUND_REL):
        data = _ensure(read_json(ROUND_REL, company_dir), company_dir)
        entries = data.get("entries") or []
        live = _live_records(root)
        claimed = [False] * len(live)
        flipped = 0
        kept = 0
        for i in range(len(entries) - 1, -1, -1):
            e = entries[i]
            if e.get("status") != "running":
                continue
            e_ts = _epoch(e.get("started_at"))
            paired = False
            for j, r in enumerate(live):
                if claimed[j] or r["ticket"] != (e.get("ticket") or "") \
                        or r["agent"] != (e.get("agent") or ""):
                    continue
                if e_ts is not None and r["epoch"] < e_ts:
                    continue
                claimed[j] = True
                paired = True
                break
            if paired:
                kept += 1
                continue
            age = (now_ts - e_ts) if e_ts is not None else float("inf")
            if age <= grace_s:
                kept += 1  # inside the dispatch-race window: hands off
                continue
            e["status"] = "failed"
            e["ended_at"] = now_iso
            e["duration_s"] = int(age) if age != float("inf") else None
            e["skip_reason"] = ("reconciled: no live spawn "
                                "(orphaned by runner restart/crash)")
            flipped += 1
        if flipped:
            _write(root, ROUND_REL, data)
    return {"reconciled": flipped, "kept_running": kept,
            "live_records": len(live)}
