#!/usr/bin/env python3
"""Hive agent harness — built-in AI agent harness.

This is the SOLE place that runs an AI agent inside hive. Every spawned agent
(going through agent-spawn.sh) uses this harness instead of the external CLI.

The harness supports:
  - Shell command execution (with safety limits)
  - MCP tool calls over HTTP (for ticket/chat/status operations)
  - Structured output compatible with existing log consumers

Responsibilities:
  1. Read a prompt from stdin or command-line argument.
  2. Run a conversation loop where the agent can:
     - Execute shell commands (via subprocess, with safety limits)
     - Call MCP tools over HTTP (for ticket/chat/status operations)
     - Write to files outside .company/ (project source code, docs, etc.)
  3. Output structured results compatible with existing log consumers.
  4. Respect safety constraints (no writes to .company/, permission limits).

Usage:
  echo "<prompt>" | agent-harness.py [--mcp-url URL] [--max-turns N]
  agent-harness.py -- "<prompt>"
  agent-harness.py --no-mcp -- "<prompt>"

Environment variables:
  HIVE_AGENT              agent name (e.g. "ceo", "vp-it", "ic-engineer")
  HIVE_DEPT               department
  HIVE_ROLE               role label (CEO, VP, IC, etc.)
  HIVE_TICKET             ticket id (optional)
  HIVE_ROOT               hive install root path
  COMPANY_DIR             .company directory path
  PROJECT_ROOT            project root (where .company/ lives)
  MCP_URL                 MCP server URL (default: http://127.0.0.1:7891/mcp)
  MAX_TURNS               max conversation turns (default: 50)
  HIVE_THINKING             thinking level: off | low | high. Unset →
                            per-role resolution: [thinking].<HIVE_AGENT>
                            (the Config tab's per-role dropdowns) >
                            [verification].thinking > [runtime].thinking >
                            the built-in role table (default off)
  HIVE_ALLOW_SHELL        if set to "false", disable shell commands
  HIVE_PROVIDER           explicit provider name (openai, anthropic, groq,
                          openrouter, ollama, google, unsloth)
  HIVE_LLM_CONNECT_TIMEOUT TCP connect timeout in seconds (default 10)
  HIVE_LLM_READ_TIMEOUT    inter-token SILENCE budget in seconds (default
                           120). The openai-style path streams (SSE), so
                           this is the longest allowed gap between chunks
                           — never the total reply time. A healthy but
                           slow endpoint (30-40 t/s, long generations)
                           must not be killed mid-reply.
  HIVE_LLM_STREAM          "0" disables SSE streaming (legacy non-
                           streaming POST; openai style only)
  HIVE_MODEL              model name (optional; [llm].model if unset)
  HIVE_API_BASE           base URL (optional; provider default if unset)
  HIVE_API_KEY            API key (optional; [llm].api_key or per-provider
                          env, e.g. OPENAI_API_KEY, if unset)
  # LLM config can also live in the [llm] section of config.toml
  # (etc/config.defaults.toml + ~/.config/hive/config.toml); env wins.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# HTTP client for MCP tool calls
# ---------------------------------------------------------------------------

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore


def call_mcp_tool(mcp_url: str, tool_name: str, arguments: dict) -> dict[str, Any]:
    """Call an MCP tool over Streamable HTTP.

    C.2: the protocol itself (initialize handshake, mcp-session-id
    header, notifications/initialized, SSE body parsing) lives in the
    shared SDK-free lib/core/mcp_http.py — httpx only, no mcp SDK.

    Returns a dict with ok/response/error keys compatible with existing
    log consumers that expect the harness result format.
    """
    if _httpx is None:
        return {
            "ok": False,
            "error": "httpx not installed — MCP tool calls disabled",
            "tool": tool_name,
        }
    if mcp_http is None:  # pragma: no cover - module sits next to this file
        return {
            "ok": False,
            "error": "mcp_http module unavailable",
            "tool": tool_name,
        }
    return mcp_http.call_tool(mcp_url, tool_name, arguments)




# ---------------------------------------------------------------------------
# Shell command execution with safety limits
# ---------------------------------------------------------------------------

# Commands that are explicitly blocked for safety
BLOCKED_COMMANDS = {
    "rm", "unlink", "rmdir", "trash-put",
    "mv", "ln", "chmod", "chown", "chgrp", "setfacl",
    "tar", "unzip", "dd", "mkfifo", "mknod",
    "truncate", "sed", "perl", "awk",
}

# rm-family commands: allowed ONLY when every path argument RESOLVES
# (realpath) strictly under the system /tmp (scratch space) AND outside
# $COMPANY_DIR — .company live state keeps the full block wherever the
# project lives (CI runners, and any box with TMPDIR=/tmp, put pytest
# tmp dirs under /tmp). Field run 2026-12-14 (hive-test): an IC tester
# that copied the repo to /tmp to verify CI behaviour finished its
# ticket's work — commit included — and was still failed (exit 1, sandbox
# violation) because of `rm -rf /tmp/it0002-check`. Scratch cleanup in
# /tmp is not a safety event. /tmp itself, any non-/tmp target
# (`..`/symlink escapes included — resolution, not prefix, decides), any
# .company target, and any other blocked command in the same chain are
# still refused.
RM_FAMILY_COMMANDS = {"rm", "unlink", "rmdir"}

# Patterns that indicate dangerous operations
BLOCKED_PATTERNS = [
    r"\brm\b.*-rf\b",          # rm -rf (even without -f is risky)
    r"\bchmod\s+777\b",        # world-writable
    r"\bchown\s+root\b",       # taking ownership
    r"\bsudo\b",               # privilege escalation
    r"\bmkfs\b",               # format disks
    r"\bshutdown\b|\breboot\b",# system shutdown
]


# G4: wrapper evasions — first tokens (bash, sh, python3, find, …) that
# are NOT on the denylist but can still write .company state.
SANDBOX_WRAPPER_PATTERNS = [
    # `bash -c`, `sh -ec`, `python3 -u -c` … — a flag token carrying the
    # inline-code flag before any positional argument. Bare
    # `bash script.sh` (how agents run the lib/tools scripts) must stay
    # legal, so only flag tokens are scanned.
    (r"\b(?:bash|sh|dash|zsh|ksh)\s+(?:-\S+\s+)*-\w*c\w*(?=\s|$)",
     "subshell -c invocation"),
    (r"\bpython\d?(?:\.\d+)?\s+(?:-\S+\s+)*-\w*c\w*(?=\s|$)",
     "python -c invocation"),
    (r"\b(?:perl|ruby)\s+(?:-\S+\s+)*-\w*[ce]\w*(?=\s|$)",
     "perl/ruby -e/-c invocation"),
    (r"\bfind\b.*\s-delete\b", "find -delete"),
    (r"\bfind\b.*\s-exec(dir)?\b", "find -exec"),
]

# 0.23: the SANCTIONED .company write channel. Agents run the script tools
# as bare `bash <install>/lib/tools/<name>.sh …` (G1: every .company write
# goes through the state layer via the script tools or MCP). The install
# is read-only from the agent side, so a command that invokes a script from
# lib/tools is a state-layer writer by architecture, not an evasion. A
# mutation made while such a command runs is reported in the stream as an
# authorized write and is NOT a sandbox violation (flagging it would error
# every doer whose work product is a .company document — the 0.23
# deliverable pipeline). Mutations from commands that invoke no lib/tools
# script (a python writer using the COMPANY_DIR env var) are still
# flagged. Residual risk (documented in _FRAMEWORK_PRIMER.md): a chained
# command that BOTH references a lib/tools script and runs a writer the
# policy regexes miss is reported as an authorized write, not a violation.
SANCTIONED_SCRIPT_RE = re.compile(r"/(lib|hive/lib)/tools/[\w./-]+\.sh\b")

# Commands whose non-flag args are WRITE targets (arg position varies).
_COMPANY_ARG_OPS = ("tee", "touch", "mkdir", "ln", "cp", "mv", "install")


def _write_targets(cmd_line: str) -> list[str]:
    """Extract write targets from a command line: redirection destinations,
    tee/touch/mkdir/ln args, the last arg of cp/mv/install, and dd of=.
    Reads (cat/ls/jq/grep, cp/mv SOURCES) are not write targets — the
    .company invariant protects writes, reads stay free."""
    targets: list[str] = []
    # Quoted redirection destinations first: `> "/path with space/f"` —
    # the unquoted capture below stops at the first space, so a quoted
    # target needs its own capture (quotes stripped). F2 hardening: the
    # install/.company write checks are only as good as the target
    # extraction.
    for m in re.finditer(r"(>>+|>)[ \t]*\"([^\"]+)\"", cmd_line):
        targets.append(m.group(2))
    for m in re.finditer(r"(>>+|>)[ \t]*'([^']+)'", cmd_line):
        targets.append(m.group(2))
    # Redirections: `>` / `>>` followed by a path token. `2>&1` never
    # matches (the char after > is & which is not a path char). A token
    # OPENING with a quote is skipped: the quoted captures above own
    # those targets, and this unquoted capture would otherwise cut a
    # quoted path at its first space (`> '/tmp/my file'` → `'/tmp/my`),
    # a phantom target that then fails every subtree check — the
    # 2026-12-12 e2e bounce: worktree writes under a spaces-in-path
    # project were refused as install tampering on the phantom token.
    # Captures are LINE-BOUNDED ([ \t]* between operator and target,
    # never \s*): in a multi-line command, a \s* gap let the capture
    # jump the newline and grab the NEXT line's first word as this
    # line's target.
    for m in re.finditer(r">>[ \t]*([^\s;|&`]+)|>[ \t]*([^>\s;|&`]+)", cmd_line):
        tok = m.group(1) or m.group(2)
        if tok and tok[0] in "\"'":
            continue
        targets.append(tok)
    # Argument-style targets. Captures are LINE-BOUNDED: [ \t]* between
    # tokens, never \s* — a multi-line command like
    #   touch '/wt/conftest.py'\nmkdir -p '/wt/tests'
    # once let `touch`'s capture swallow the newline and take `mkdir`
    # from the NEXT line as one of its arguments — a phantom target that
    # resolved under the repo and bounced a legitimate worktree write
    # as install tampering (the 2026-12-12 e2e bounce).
    for op in _COMPANY_ARG_OPS:
        for m in re.finditer(
                r"\b" + op + r"[ \t]+((?:[^\s;|&`]+[ \t]*)*)", cmd_line):
            # Tokenize with quotes INTACT — a quoted path with spaces is
            # ONE token, not two — then strip the quotes. A plain .split()
            # cut `touch '/path with space/x'` at the space, producing the
            # phantom `'/path` (which resolved nowhere and silently let a
            # QUOTED install target with spaces slip past the check — a
            # bypass) and, on the worktree side, blocking legitimate
            # writes on a phantom token (the 2026-12-12 e2e bounce).
            args = []
            for tm in re.finditer(r"'[^']*'|\"[^\"]*\"|\S+", m.group(1)):
                a = tm.group(0)
                if len(a) >= 2 and a[0] == a[-1] and a[0] in "\"'":
                    a = a[1:-1]
                if a and not a.startswith("-"):
                    args.append(a)
            if op in ("cp", "mv", "install"):
                if args:
                    targets.append(args[-1])      # destination only
            elif op == "ln":
                if args:
                    targets.append(args[-1])      # link name
            else:
                targets.extend(args)
    # dd of=PATH
    m = re.search(r"\bdd\b[^;&|]*\bof=(\S+)", cmd_line)
    if m:
        targets.append(m.group(1))
    return targets


def _in_company(target: str, company_real: str, cwd: str | None) -> bool:
    base = cwd or os.getcwd()
    resolved = os.path.realpath(os.path.join(base, target))
    return resolved == company_real or resolved.startswith(company_real + os.sep)


def _install_lib_dir() -> str | None:
    """F2: the install's lib/ tree — runtime code that is READ-ONLY from
    the agent side. The policy layer refuses write targets under the whole
    install root; this backstop snapshots lib/ (the venv/share trees sit
    outside the snapshot for cost — a policy-visible write there is still
    refused up front)."""
    root = (os.environ.get("HIVE_INSTALL_DIR")
            or os.environ.get("HIVE_ROOT") or "")
    if not root:
        return None
    lib = os.path.join(root, "lib")
    return lib if os.path.isdir(lib) else None


def _segment_is_rm_tmp(segment: str, cwd: str | None) -> bool:
    """True when every non-flag token of an rm-family segment RESOLVES
    (realpath) strictly under the system /tmp — `/tmp` itself does NOT
    qualify — and resolves OUTSIDE $COMPANY_DIR.

    Two exclusions keep the allowance strictly scratch:
    - realpath resolution: a lexical `/tmp/` prefix match qualifies
      `..` and symlink escapes (`rm -rf /tmp/../etc`, a cwd-relative
      `..`, the bare `/tmp/` root); resolution closes all of them.
    - $COMPANY_DIR: .company live state keeps the full rm block
      wherever the project lives. CI runners (TMPDIR=/tmp) place pytest
      tmp dirs under /tmp — without this exclusion a company-under-/tmp
      would make `rm .company/…` policy-legal (the CI-red
      TestSnapshotBackstop::test_deletion_is_flagged, runs #376–#378,
      2026-12-14)."""
    toks = segment.split()
    paths = [t for t in toks[1:] if not t.startswith("-")]
    if not paths:
        return False
    base = os.path.realpath(cwd) if cwd else ""
    tmp_real = os.path.realpath("/tmp")
    company = os.environ.get("COMPANY_DIR")
    company_real = os.path.realpath(company) if company else ""
    for p in paths:
        if p.startswith("/"):
            resolved = os.path.realpath(p)
        elif base:
            resolved = os.path.realpath(os.path.join(base, p))
        else:
            return False
        if not resolved.startswith(tmp_real + os.sep):
            return False
        if (company_real and (resolved == company_real
                              or resolved.startswith(company_real + os.sep))):
            return False
    return True


def is_safe_command(cmd_line: str, cwd: str | None = None) -> tuple[bool, str]:
    """Check if a shell command is safe to execute.

    Returns (is_safe, reason_if_unsafe). G4: covers wrapper evasions
    (bash -c, python -c, find -exec/-delete, …) and any command whose
    write targets resolve inside $COMPANY_DIR — the .company boundary is
    technical, not prompt-only.
    """
    # Extract the base command
    parts = cmd_line.strip().split()
    if not parts:
        return False, "empty command"

    base_cmd = Path(parts[0]).name

    # /tmp-scoped rm allowance (see RM_FAMILY_COMMANDS): permitted only
    # when EVERY segment of the command is an rm-family op whose paths are
    # all strictly under /tmp/. Compound chains keep their other guards —
    # a blocked command or dangerous pattern anywhere in the line still
    # refuses the whole thing.
    segments = [s.strip() for s in re.split(r"&&|\|\||[;|]", cmd_line) if s.strip()]
    rm_tmp_ok = bool(segments) and any(
        Path(s.split()[0]).name in RM_FAMILY_COMMANDS for s in segments)
    if rm_tmp_ok:
        for s in segments:
            c = Path(s.split()[0]).name
            if c in BLOCKED_COMMANDS and c not in RM_FAMILY_COMMANDS:
                rm_tmp_ok = False
                break
            if c in RM_FAMILY_COMMANDS and not _segment_is_rm_tmp(s, cwd):
                rm_tmp_ok = False
                break

    if base_cmd in BLOCKED_COMMANDS:
        if not (rm_tmp_ok and base_cmd in RM_FAMILY_COMMANDS):
            return False, f"command '{base_cmd}' is blocked for safety"

    # Check for dangerous patterns
    for pattern in BLOCKED_PATTERNS:
        if rm_tmp_ok and pattern.startswith(r"\brm\b"):
            continue  # the rm segments are /tmp-scoped scratch, checked above
        if re.search(pattern, cmd_line):
            return False, f"command matches dangerous pattern: {pattern}"

    # G4: wrapper evasions
    for pattern, label in SANDBOX_WRAPPER_PATTERNS:
        if re.search(pattern, cmd_line):
            return False, (f"sandbox policy: {label} can write .company "
                           f"live state — use MCP tools / script tools for "
                           f".company writes, plain commands for the rest")

    # G4: write targets inside $COMPANY_DIR
    company = os.environ.get("COMPANY_DIR")
    if company:
        company_real = os.path.realpath(company)
        for target in _write_targets(cmd_line):
            if _in_company(target, company_real, cwd):
                return False, (f"sandbox policy: command writes to .company "
                               f"live state ({target}) — .company is written "
                               f"only through MCP tools / script tools")
        # Absolute-path mention + any write op: block even when the target
        # cannot be resolved (variables, indirection).
        if (company_real in cmd_line and
                re.search(r">|\b(?:tee|cp|mv|touch|mkdir|ln|install|dd)\b",
                          cmd_line)):
            return False, ("sandbox policy: command touches .company live "
                           "state with a write operation — use MCP tools / "
                           "script tools for .company writes")

    # F2 (overnight run 2026-12-12): the install is read-only from the
    # agent side — a prompt convention until now. An IC editing
    # $HIVE_ROOT/lib/tools/release-test-suite.sh in place (its only trace:
    # its own ticket comment) proved the convention alone is not enough.
    # Write targets resolving under the install root are refused up front,
    # exactly like .company write targets.
    install_root = (os.environ.get("HIVE_INSTALL_DIR")
                    or os.environ.get("HIVE_ROOT") or "")
    if install_root:
        install_real = os.path.realpath(install_root)
        # Same fallback _in_company uses: with no explicit cwd the
        # harness process's own working directory IS the working tree.
        cwd_real = os.path.realpath(cwd or os.getcwd())
        # Working-tree roots whose subtree is legitimate agent work even
        # when it lives UNDER the install root (hive's own dev repo — the
        # test suite runs with HIVE_INSTALL_DIR=repo and its scratch
        # projects under it):
        #   * the cwd, when strictly under the install;
        #   * $PROJECT_ROOT, when at-or-under the install — the agents'
        #     worktrees hang off PROJECT_ROOT/.worktrees, and the runner
        #     chain does not cd into the project, so the harness cwd can
        #     be the repo itself (or pytest's cwd) while the write target
        #     is a perfectly ordinary worktree file. Without this the
        #     2026-12-12 full-round e2e bounced every code ticket:
        #     "engineer exited 0 but added no commit" — the commit's
        #     `cat > worktree/calc.py` was refused as install tampering.
        # In the field PROJECT_ROOT is disjoint from the install, so
        # neither root ever matches and the protection stays absolute.
        work_roots = []
        if cwd_real.startswith(install_real + os.sep):
            work_roots.append(cwd_real)
        project_root = os.environ.get("PROJECT_ROOT") or ""
        if project_root:
            pr_real = os.path.realpath(project_root)
            if (pr_real == install_real
                    or pr_real.startswith(install_real + os.sep)):
                work_roots.append(pr_real)
        for target in _write_targets(cmd_line):
            if _in_company(target, install_real, cwd):
                resolved = os.path.realpath(
                    os.path.join(cwd or os.getcwd(), target))
                if any(resolved == w or resolved.startswith(w + os.sep)
                       for w in work_roots):
                    continue
                return False, ("sandbox policy: command writes to the hive "
                               "install (" + target + ") — the install is "
                               "read-only from the agent side; write project "
                               "files in the worktree, and .company state "
                               "through MCP tools / script tools")

    return True, ""


def _snapshot_company(company_dir: str | None) -> dict[str, int] | None:
    """G4 backstop: relpath -> mtime_ns for every file under .company.
    Returns None when there is nothing to snapshot."""
    if not company_dir or not os.path.isdir(company_dir):
        return None
    snap: dict[str, int] = {}
    for root, _dirs, files in os.walk(company_dir):
        for name in files:
            p = os.path.join(root, name)
            try:
                snap[os.path.relpath(p, company_dir)] = os.stat(p).st_mtime_ns
            except OSError:
                pass
    return snap


def _company_diff(before: dict[str, int], after: dict[str, int]) -> list[str]:
    """Paths added, deleted, or modified under .company between snapshots."""
    changed = [p for p, m in after.items() if before.get(p) != m]
    changed += [p for p in before if p not in after]
    return sorted(changed)


def run_shell_command(cmd_line: str, cwd: str | None = None,
                      timeout: int = 120,
                      company_dir: str | None = None) -> dict[str, Any]:
    """Execute a shell command safely.

    Returns a dict with ok/exit_code/stdout/stderr compatible with existing
    log consumers. G4 additions:
      * ``sandbox_blocked`` — the policy refused the command pre-execution
        (it never ran).
      * ``company_mutated`` — the post-execution snapshot found paths under
        .company/ added, deleted, or modified (the command ran and touched
        live state anyway; the mutation is flagged, never rolled back).
    """
    # Check safety
    is_safe, reason = is_safe_command(cmd_line, cwd=cwd)
    if not is_safe:
        return {
            "ok": False,
            "exit_code": 1,
            "stdout": "",
            "stderr": f"Command blocked: {reason}",
            "command": cmd_line,
            "sandbox_blocked": True,
        }

    # G4 backstop: snapshot .company before the command runs.
    company = company_dir or os.environ.get("COMPANY_DIR")
    before = _snapshot_company(company)
    # F2 backstop: the install's lib/ tree is runtime code — snapshot it
    # too, so an indirection the policy missed (a script file writing into
    # the install) is still flagged after the fact.
    install_lib = _install_lib_dir()
    before_install = _snapshot_company(install_lib)

    # Run the command
    try:
        result = subprocess.run(
            cmd_line,
            shell=True,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=timeout,
        )
        out = {
            "ok": result.returncode == 0,
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "command": cmd_line,
        }
    except subprocess.TimeoutExpired as e:
        out = {
            "ok": False,
            "exit_code": 124,
            "stdout": e.stdout or "",
            "stderr": f"timeout after {timeout}s: {e.stderr or ''}",
            "command": cmd_line,
        }
    except Exception as e:
        out = {
            "ok": False,
            "exit_code": 1,
            "stdout": "",
            "stderr": f"execution error: {type(e).__name__}: {e}",
            "command": cmd_line,
        }

    # G4 backstop: a killed/timed-out command may still have written.
    if before is not None:
        mutated = _company_diff(before, _snapshot_company(company))
        # The spawn wrapper (agent-spawn.sh) tees this harness's stdout
        # into .company/logs/streams/<id>.jsonl. tee's appends of the
        # harness's OWN stream events (the tool_use line printed just
        # before the command, flushed between the two snapshots) land in
        # the diff and get attributed to the agent's command — a race
        # (2026-11-08 CI flake: test_spawn_env failed with its own
        # stream file "modified", exit 1 on clean spawns). The current
        # spawn's own stream file is harness telemetry, not a command
        # mutation: exclude exactly that path (HIVE_STREAM_FILE, set by
        # agent-spawn.sh).
        # H1 (2026-12-13 field run): the sprint runner ALSO appends the
        # same stdout to a per-agent log under .company/logs/ (ceo.log,
        # vp-<dept>.log, releases/…-verify.log) via HIVE_AGENT_LOG. That
        # append lands in the same async window as the tee above and, for
        # a fast bash block, fell between the two snapshots and was blamed
        # on the agent's command — a complete CEO plan judged
        # sandbox-violation over a read-only `cat`. Same telemetry, same
        # path-exact exclusion; any OTHER .company write is still flagged.
        for _tel_var in ("HIVE_STREAM_FILE", "HIVE_AGENT_LOG"):
            _tel = os.environ.get(_tel_var)
            if not _tel or not company:
                continue
            try:
                rel = os.path.relpath(_tel, company)
            except ValueError:
                continue  # different drive (Windows) — cannot relativize
            mutated = [m for m in mutated if m != rel]
        # K1 (field run 2026-12-14, vp-it): the path-exact exclusions above
        # cover the two KNOWN harness writers, but .company/logs/ is the
        # telemetry TREE — company-health.sh appends health.log on a timer,
        # independent of any agent command; llm-usage.log, mcp-server.log
        # and logs/active/ are daemon-written too. The mtime diff cannot
        # tell processes apart, so ANY command whose execution window
        # overlapped a daemon append was blamed: vp-it's read-only
        # `command -v ruff ... ; gh auth status` probe took a "SANDBOX
        # VIOLATION ... flag this in your final message" for a health.log
        # append. The whole telemetry subtree is excluded from attribution.
        # K1b (same field run, fresh company): derived state is daemon-owned
        # too — the rebuild daemon rewrites roster.json and
        # departments/<dept>/status.json + status-history.jsonl every 60s
        # ("nothing else writes them", AGENTS.md). The CEO's read-only ls/
        # find recon overlapped one rebuild window and was blamed for every
        # department's status files. Derived state is rebuilt from
        # source-of-truth within a minute of ANY rogue write, so attribution
        # adds nothing here — exclude it too. Real state (tickets/, sprints/,
        # chat/, gates.json, state/) stays covered — a rogue concurrent write
        # there is still flagged (the backstop does not go blind).
        def _daemon_owned(rel: str) -> bool:
            p = rel.replace(os.sep, "/")
            if p.startswith("logs/") or p == "roster.json":
                return True
            # Field run 2026-12-14 (hive-test): company-health.sh rewrites
            # status/last-ticket-disk-report and status/last-worktree-
            # cleanup, and the org-chart-rebuild daemon rewrites
            # org-chart.json — concurrent writes landing inside a command's
            # before/after window were attributed to the AGENT, failing a
            # completed run (IT-0002's tester: exit 1, sandbox-violation,
            # work intact). Derived state is rebuilt from ticket state
            # every 60s, so excluding these costs no detection: real agent
            # writes to .company are still blocked statically
            # (is_safe_command) and still snapshotted everywhere else.
            if p.startswith("status/") or p == "org-chart.json":
                return True
            parts = p.split("/")
            return (len(parts) == 3 and parts[0] == "departments"
                    and parts[2] in ("status.json", "status-history.jsonl"))
        mutated = [m for m in mutated if not _daemon_owned(m)]
        if mutated:
            out["company_mutated"] = mutated
            if SANCTIONED_SCRIPT_RE.search(cmd_line):
                out["company_write_sanctioned"] = True

    # F2 backstop: install lib/ mutations. The overnight run's actual
    # incident: an IC edited $HIVE_ROOT/lib/tools/release-test-suite.sh in
    # place and the runner never noticed. __pycache__/.pyc churn is
    # bytecode cache, not a source mutation — excluded, like the spawn
    # wrapper's own stream file is for .company.
    if before_install is not None:
        mutated_install = _company_diff(
            before_install, _snapshot_company(install_lib))
        mutated_install = [m for m in mutated_install
                           if "__pycache__" not in m.split(os.sep)]
        if mutated_install:
            out["install_mutated"] = mutated_install
    return out


# ---------------------------------------------------------------------------
# LLM API integration — OpenAI-compatible endpoints
# ---------------------------------------------------------------------------

try:
    import httpx as _httpx
except ImportError:
    _httpx = None  # type: ignore


# Wire dialects and the provider registry live in core/llm_providers.py
# (B.2), and the MCP-over-HTTP client in core/mcp_http.py. G6: lib/core
# is a package, so these are NORMAL imports — the
# by-file import hacks are gone, and there is NO inline
# wire fallback in this file. A missing module fails loudly at spawn time
# (naming the module) instead of silently degrading to the openai-only
# wire; `hive doctor` / the A2 --selftest probe run this exact import
# path, so a dead import surfaces in doctor, not in a field run.
_LIB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
try:
    from core import llm_providers  # noqa: F401
    from core import mcp_http  # noqa: F401
except ImportError as _imp_err:  # pragma: no cover - exercised by G6 test
    raise ImportError(
        f"agent-harness: required wiring module unavailable: {_imp_err}. "
        f"lib/core must be importable as a package (lib/ on sys.path); "
        f"refusing to start with a degraded wire."
    ) from _imp_err


def detect_provider(api_base: str) -> str:
    """Detect the provider from the API base URL (G6: the registry is the
    ONLY implementation — the inline pattern list that drifted from it,
    google entry and all, is gone)."""
    return llm_providers.detect_provider(api_base)


def wire_style(api_style: str | None, api_base: str | None) -> str:
    """Resolve the wire dialect: explicit api_style wins; otherwise
    detect it from the base URL (B.2 fallback path)."""
    if api_style:
        return api_style
    provider = detect_provider(api_base or "")
    return llm_providers.style_for_provider(provider)


# Per-role thinking defaults (the HIVE_THINKING env var and the
# [thinking] section's per-role keys override any of these). Verification
# reviews diffs and logic, so it thinks; deliverable
# writers (ic-admin) are the turn-heavy cost center, so they get a bounded
# budget; code agents run with thinking off for speed. 2026-12-16 overnight
# run: ic-admin was 64% of all LLM calls. Switch is llama.cpp's
# chat_template_kwargs.enable_thinking (measured 0 vs 38 reasoning tokens
# on the field box).
THINKING_BY_AGENT = {
    "verification-ic": "high",
    "verification-ic-admin": "high",
    "ic-admin": "low",
}
THINKING_DEFAULT = "off"
VALID_THINKING = ("off", "low", "high")


def _config_value(section: str, key: str, default=None):
    """One value from a config section of the merged config (the
    dashboard Config tab's live-settings layer) — ``default`` when
    absent or unreadable. Precedence stays env > config > table:
    callers check the HIVE_* env vars (one-shot operator overrides)
    first; the per-role tables and built-in defaults come after. A
    config read that fails for ANY reason is silent — a settings
    layer must never crash a spawn."""
    try:
        import sys
        lib_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if lib_root not in sys.path:
            sys.path.insert(0, lib_root)
        import hive_config
        v = hive_config.get(section, key, None)
        return default if v in (None, "") else v
    except Exception:
        return default


def _runtime_config(key: str, default=None):
    """One ``[runtime]`` value (harness behavior knobs)."""
    return _config_value("runtime", key, default)


def _verification_config(key: str, default=None):
    """One ``[verification]`` value — the verification agents' profile
    layer (their own provider, model, endpoint and thinking, split
    from the default ``[llm]`` layer). An empty value means "inherit",
    so callers see ``default``."""
    return _config_value("verification", key, default)


def _resolve_max_turns(cli_max: int | None = None) -> int:
    """The conversation-turn cap for a run. Precedence: the
    --max-turns arg (the MAX_TURNS env path) > ``[verification]
    max_turns`` for verification agents (>0; 0 = inherit) >
    ``[runtime] max_turns`` > 50."""
    if cli_max is not None:
        return cli_max
    if (os.environ.get("HIVE_AGENT", "")).startswith("verification"):
        try:
            v = int(_verification_config("max_turns", 0))
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            return v
    return _runtime_config("max_turns", 50)


def resolve_thinking(agent: str | None = None,
                     explicit: str | None = None) -> str:
    """Resolve the thinking level for an agent run.

    Precedence: explicit ``explicit`` (the HIVE_THINKING env var) wins
    when valid; then the per-role ``[thinking]`` layer keyed on
    ``agent`` (the dashboard's per-role thinking dropdowns — the most
    specific config layer); then ``[verification] thinking`` for
    verification agents (the profile layer — the default/verification
    thinking split is set there); then ``[runtime] thinking`` (the
    dashboard's live adjuster, every agent); then the per-role table
    keyed on ``agent`` (HIVE_AGENT); otherwise THINKING_DEFAULT. An
    invalid explicit value falls back to the default rather than
    crashing the spawn; an invalid per-role value falls through to the
    next layer.
    """
    if explicit:
        if explicit in VALID_THINKING:
            return explicit
        return THINKING_DEFAULT
    agent = agent or os.environ.get("HIVE_AGENT", "")
    if agent:
        v = _config_value("thinking", agent)
        if v in VALID_THINKING:
            return v
    if agent.startswith("verification"):
        v = _verification_config("thinking")
        if v in VALID_THINKING:
            return v
    cfg = _runtime_config("thinking")
    if cfg in VALID_THINKING:
        return cfg
    return THINKING_BY_AGENT.get(agent, THINKING_DEFAULT)


def build_request_payload(
    messages: list[dict],
    model: str,
    temperature: float = 0.7,
    max_tokens: int = 8192,
    api_style: str | None = None,
    api_base: str | None = None,
    thinking: str | None = None,
) -> dict:
    """Build the request body in the wire dialect's native shape.

    Dialect resolution (B.2): explicit api_style > detection from the
    base URL. Shape building itself lives in llm_providers.build_payload.
    ``thinking`` (off/low/high) maps to chat_template_kwargs on the
    openai dialect; other dialects ignore it.
    """
    style = wire_style(api_style, api_base if api_base is not None else os.environ.get("HIVE_API_BASE", ""))
    return llm_providers.build_payload(style, messages, model, temperature,
                                       max_tokens, thinking=thinking)


def build_headers(api_base: str, api_key: str | None = None,
                  api_style: str | None = None,
                  provider: str = "") -> dict[str, str]:
    """Build headers for the API request (auth header per wire dialect)."""
    style = wire_style(api_style, api_base)
    return llm_providers.build_headers(style, api_key, provider=provider)


def parse_response(resp: httpx.Response, api_style: str | None = None,
                   api_base: str | None = None) -> dict[str, Any]:
    """Parse the API response into a standardized format.

    Handles every wire dialect (openai / anthropic / gemini).
    Returns a dict with ok/content/model/usage/error keys.
    """
    try:
        data = resp.json()
    except json.JSONDecodeError:
        return {
            "ok": False,
            "error": f"Invalid JSON response: {resp.text[:200]}",
        }

    style = wire_style(api_style, api_base if api_base is not None else os.environ.get("HIVE_API_BASE", ""))
    return llm_providers.parse_response_body(style, data)


def _log_llm_usage(company_dir: str | None, caller: str, mode: str,
                   model: str, turn: int, usage: dict, response: str) -> None:
    """B2: append one entry to .company/logs/llm-usage.log (the rename of
    the retired llm-tiny.log; readers accept both names for one release).
    One entry per LLM call so `hive llm stats`/`tail` can show who burned
    which endpoint and what came back. Fault-tolerant: a logging hiccup
    must never break the agent loop."""
    if not company_dir:
        return
    try:
        log_dir = os.path.join(company_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        # C3: record up to 500 chars of the FULL response (multi-line
        # allowed) plus a truncated flag. The old record kept only the
        # first 200 chars of the FIRST line — the 0.10.0 field run's
        # broken tool call sat after the first sentence and was invisible
        # in the one log built for post-mortems.
        response_text = response or ""
        response_record = response_text[:500]
        entry = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "caller": caller or "harness",
            "mode": mode,
            "model": model or "",
            "turn": turn,
            "tokens": (usage or {}).get("total_tokens", 0),
            # B1 (0.9.0): per-call cost. The provider's usage block carries
            # total_cost_usd when the model is priced (llm_providers
            # .parse_response_body computes it); providers that report no
            # cost leave it 0.0. Readers (hive llm stats) treat a missing
            # cost_usd on OLD entries as 0 — never a parse error.
            "cost_usd": float((usage or {}).get("total_cost_usd", 0.0) or 0.0),
            "response": response_record,
            "truncated": len(response_text) > 500,
        }
        with open(os.path.join(log_dir, "llm-usage.log"), "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


class _StreamHTTPError(Exception):
    """M1: non-2xx status from a streaming attempt, carrying enough for
    the caller's retry ladder (status, body, headers) to apply the same
    rate-limit / server-error / client-error policy as the legacy path."""

    def __init__(self, status: int, text: str, headers: dict):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.text = text
        self.headers = headers


def _openai_stream_attempt(client, url: str, payload: dict,
                           headers: dict, model: str) -> dict:
    """M1 (2026-12-14 field report): one STREAMING (SSE) attempt against
    an OpenAI-compatible endpoint.

    The non-streaming POST this replaces could not tell "still generating"
    from "hung": a server sends no bytes until the FULL reply exists, so
    the read timeout was really a cap on TOTAL generation time — any reply
    slower than the budget (~4k tokens at 30-40 t/s vs the 120s default)
    was killed mid-generation and retried from scratch, three times, and
    the outage breaker then halted a perfectly healthy company overnight.
    With SSE the read timeout measures the gap BETWEEN chunks: the request
    only dies on SILENCE for the budget, never while tokens flow.

    Returns the standardized {ok, content, model, usage} dict — the SSE
    deltas are re-assembled into a synthetic non-streaming body and run
    through the same parse_response_body normalizer, so every downstream
    consumer (usage log, cost tracking, G1 verdict) sees the identical
    shape. Raises _StreamHTTPError on non-2xx; httpx timeout/transport
    exceptions propagate — the caller's retry ladder owns them.
    """
    content_parts: list[str] = []
    usage: dict = {}
    resp_model = model

    def _consume(lines):
        nonlocal usage, resp_model
        for raw in lines:
            line = (raw or "").strip()
            if not line.startswith("data:"):
                continue  # SSE comments/keepalives, event:/id:/retry: fields
            data = line[len("data:"):].strip()
            if not data or data == "[DONE]":
                continue
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue  # keepalive junk mid-stream is never fatal
            if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                usage = chunk["usage"]
            if chunk.get("model"):
                resp_model = chunk["model"]
            for choice in chunk.get("choices") or []:
                delta = (choice or {}).get("delta") or {}
                piece = delta.get("content")
                if piece:
                    content_parts.append(piece)

    with client.stream("POST", url, json=payload, headers=headers) as resp:
        if resp.status_code not in (200, 201):
            body = resp.read().decode("utf-8", "replace")
            raise _StreamHTTPError(resp.status_code, body, dict(resp.headers))
        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            _consume(resp.iter_lines())
        else:
            # The server ignored stream:true and answered with a plain body
            # (compat server, buffering proxy, or a test stub). Parse it the
            # legacy way — streaming is an optimization, never a hard
            # requirement on the peer. A body that is secretly SSE under a
            # mislabelled content-type still goes through the line parser.
            body = resp.read().decode("utf-8", "replace")
            if body.lstrip().startswith("data:"):
                _consume(body.splitlines())
            else:
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return {"ok": False,
                            "error": (f"Invalid response "
                                      f"(content-type={ctype or 'unknown'}): "
                                      f"{body[:200]}")}
                return llm_providers.parse_response_body("openai", data)

    synthetic = {
        "choices": [{"message": {"role": "assistant",
                                 "content": "".join(content_parts)}}],
        "model": resp_model,
        "usage": usage,
    }
    return llm_providers.parse_response_body("openai", synthetic)


def call_llm_api(
    messages: list[dict],
    api_base: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    retries: int = 3,
    api_style: str | None = None,
    provider: str | None = None,
    thinking: str | None = None,
) -> dict[str, Any]:
    """Call an LLM API with retry logic, in the provider's native wire shape.

    Supports every registered provider (B.2): openai, anthropic, groq,
    openrouter, ollama, google. The wire dialect comes from `api_style`
    (explicit provider selection, the primary path since B.2) or falls
    back to detection from the base URL.

    Args:
        messages: Conversation history as list of {role, content} dicts.
        api_base: Base URL for the LLM API (e.g., https://api.openai.com/v1).
        model: Model name to use (e.g., gpt-4o, gemini-2.0-flash).
        api_key: API key for authentication.
        temperature: Sampling temperature (0.0-2.0). Default 0.7.
        max_tokens: Maximum tokens in response. Default 8192.
        retries: Number of retry attempts for transient failures. Default 3.
        api_style: Wire dialect ("openai" | "anthropic" | "gemini");
            resolved from the explicit provider when omitted.
        provider: Provider name (for attribution headers + error reports).
        thinking: off|low|high; None resolves per-role (HIVE_THINKING env
            beats the HIVE_AGENT table, which beats the default).

    Returns:
        Dict with ok/content/model/usage/error keys. On failure the error
        names the provider and base URL attempted, the HTTP status, and a
        truncated response body.
    """
    base = api_base or os.environ.get("HIVE_API_BASE")
    mdl = model or os.environ.get("HIVE_MODEL", "gpt-4o")
    key = api_key or os.environ.get("HIVE_API_KEY")
    temp = temperature if temperature is not None else float(os.environ.get("HIVE_TEMPERATURE", "0.7"))
    max_tok = max_tokens if max_tokens is not None else int(os.environ.get("HIVE_MAX_TOKENS", "8192"))

    if not base:
        return {
            "ok": False,
            "error": ("No LLM API configured — set HIVE_PROVIDER + HIVE_MODEL + "
                      "HIVE_API_BASE (+ HIVE_API_KEY) or the [llm] section of "
                      "config.toml"),
            "model": mdl,
        }

    if _httpx is None:
        return {
            "ok": False,
            "error": "httpx not installed — LLM calls disabled",
            "model": mdl,
        }

    style = wire_style(api_style, base)
    headers = build_headers(base, key, api_style=style, provider=provider or "")
    payload = build_request_payload(messages, mdl, temp, max_tok, api_style=style,
                                    thinking=resolve_thinking(explicit=thinking))

    url = llm_providers.endpoint_url(base, style, mdl)
    if not url:
        return {
            "ok": False,
            "error": (f"Cannot derive request URL (provider={provider or style}, "
                      f"base_url={base}) — this wire style needs a model name"),
            "model": mdl,
        }

    def _err(status: int, body: str, extra: str = "") -> dict:
        return {
            "ok": False,
            "error": (f"LLM API failed (provider={provider or style}, "
                      f"base_url={base}{extra}, HTTP {status}): {body[:300]}"),
            "model": mdl,
        }

    # F6: one 120s timeout for everything meant a dead endpoint could eat
    # the full 120s on the TCP handshake alone per attempt — and
    # TimeoutException had no backoff between retries. After a power outage
    # the first failed spawn took ~5 minutes before it even counted toward
    # the outage breaker (field run 2026-11-06: vp-rd, 308s). Short connect
    # timeout + long read/generation timeout, both env-overridable.
    try:
        _connect_to = float(os.environ.get("HIVE_LLM_CONNECT_TIMEOUT", "10"))
        _read_to = float(os.environ.get("HIVE_LLM_READ_TIMEOUT", "120"))
    except ValueError:
        _connect_to, _read_to = 10.0, 120.0
    _timeout = _httpx.Timeout(_read_to, connect=_connect_to)

    # M1: stream the openai-style path so HIVE_LLM_READ_TIMEOUT becomes an
    # inter-token SILENCE budget instead of a total-generation-time cap
    # (see _openai_stream_attempt). anthropic/gemini styles keep the legacy
    # non-streaming call; HIVE_LLM_STREAM=0 is the escape hatch for a peer
    # that mishandles SSE.
    stream_enabled = (style == "openai"
                      and os.environ.get("HIVE_LLM_STREAM", "1") != "0")
    if stream_enabled:
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})

    last_error = None
    for attempt in range(retries):
        try:
            with _httpx.Client(timeout=_timeout) as client:
                if stream_enabled:
                    return _openai_stream_attempt(client, url, payload,
                                                  headers, mdl)
                resp = client.post(url, json=payload, headers=headers)

                if resp.status_code == 429:  # Rate limit
                    retry_after = int(resp.headers.get("Retry-After", 2 ** attempt))
                    import time as _time
                    _time.sleep(retry_after)
                    last_error = _err(429, resp.text, " (rate limited)")
                    continue

                if resp.status_code not in (200, 201):
                    last_error = _err(resp.status_code, resp.text)
                    if resp.status_code >= 500:
                        # Server error — retry
                        continue
                    break  # Client error — don't retry

                return parse_response(resp, api_style=style, api_base=base)

        except _StreamHTTPError as e:
            if e.status == 429:  # Rate limit — same policy as the legacy path
                retry_after = int(e.headers.get("Retry-After", 2 ** attempt))
                import time as _time
                _time.sleep(retry_after)
                last_error = _err(429, e.text, " (rate limited)")
                continue
            last_error = _err(e.status, e.text)
            if e.status >= 500:
                if attempt < retries - 1:
                    import time as _time
                    _time.sleep(2 ** attempt)
                continue
            break  # Client error — don't retry

        except _httpx.TimeoutException as e:
            # M1: in streaming mode this is the inter-token gap — the
            # endpoint went silent for the whole budget mid-reply. In
            # legacy mode it still means "no response within budget".
            if isinstance(e, _httpx.ConnectTimeout):
                last_error = _err(0, "connect timed out")
            else:
                last_error = _err(0, f"server silent for {_read_to:g}s — "
                                     "no data on the wire (stall)")
            if attempt < retries - 1:
                import time as _time
                _time.sleep(2 ** attempt)  # backoff: a black-holing endpoint won't heal instantly
            continue
        except _httpx.ConnectError as e:
            last_error = _err(0, f"connection error: {e}")
            if attempt < retries - 1:
                import time as _time
                _time.sleep(2 ** attempt)  # Exponential backoff
            continue
        except _httpx.TransportError as e:
            # M1: connection broke mid-stream (peer reset, truncated
            # body) — transient at this layer; retry with backoff.
            last_error = _err(0, f"connection broke: {type(e).__name__}: {e}")
            if attempt < retries - 1:
                import time as _time
                _time.sleep(2 ** attempt)
            continue
        except Exception as e:
            last_error = _err(0, f"{type(e).__name__}: {e}")
            break  # Non-retryable error

    return {
        "ok": False,
        "error": f"LLM API failed after {retries} attempts: "
                 f"{last_error.get('error') if isinstance(last_error, dict) else last_error}",
        "model": mdl,
    }


# Agent conversation loop
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = textwrap.dedent("""\
You are an agent in the Hive orchestration framework. You work on a project as 
part of a virtual company. Your role, department, and assignment are provided 
in your prompt.

## Capabilities

### Shell Commands
You can execute shell commands by wrapping them in bash blocks. Use the
standard fenced form — a ```bash fence, the command, then the closing fence:

```bash
cat /path/to/file.txt
```

Two alternate spellings are also accepted (prefer the standard form):

```bash: cat /path/to/file.txt```

```
bash: cat /path/to/file.txt
```

Safety rules:
- You CAN read/write files outside .company/
- You MUST NOT write to .company/ (use MCP tools instead)
- Some dangerous commands are blocked (rm -rf, chmod 777, sudo, etc.)

### MCP Tools
You can call hive MCP tools by wrapping them in mcp blocks. Use the
standard fenced form:

```mcp
ticket_create(dept="backend", type="feature", priority="high", title="Add API endpoint", description="...")
```

The same two alternate spellings are accepted for mcp blocks as for bash:

```mcp: ticket_create(dept="backend", type="feature", priority="high", title="Add API endpoint", description="...")```

```
mcp: ticket_create(dept="backend", type="feature", priority="high", title="Add API endpoint", description="...")
```

Available tools depend on what's configured. Check the MCP tool list if unsure.
Tool names are PLAIN (ticket_create, ticket_get, ...) — never mcp__-prefixed.

### File Operations
For file reads, use:

```bash
cat /path/to/file
```

For file writes outside .company/, use:

```bash
cat > /path/to/file << 'HEREDOC'
content
HEREDOC
```

## Rules
- Be concise and focused on your assignment.
- Execute shell commands and MCP tools as needed to complete your task.
- When your work is done, finish by running `exit 0` in a bash block —
  that ends your turn (the system continues automatically). Ending with
  plain text and no command block also ends your turn. Do NOT repeat
  exit/completion messages: one `exit 0` is enough.
- Do NOT spawn other agents — that's the system's job.
- Do NOT touch PRs directly — use ticket operations instead.
""")

# F4: a standalone `exit` / `exit <n>` bash block is the agent's explicit
# "I am done" signal (stage prompts say "EXIT"; see run_agent).
_EXIT_RE = re.compile(r"^exit(?:\s+(\d{1,3}))?$")


def _exit_signal(cmd: str) -> int | None:
    """Return the exit code if cmd is a standalone agent-exit signal
    ('exit' or 'exit <n>' as the ENTIRE command), else None. Only exact
    single-statement forms count — an exit embedded in a compound or
    multi-line script keeps executing normally."""
    m = _EXIT_RE.match(cmd.strip())
    return int(m.group(1) or 0) if m else None


def run_agent(
    prompt: str,
    mcp_url: str | None = None,
    no_mcp: bool = False,
    max_turns: int = 50,
    cwd: str | None = None,
    api_base: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    provider: str | None = None,
    api_style: str | None = None,
) -> dict[str, Any]:
    """Run the agent conversation loop.

    Args:
        prompt: The user's assignment prompt.
        mcp_url: MCP server URL (default from env or http://127.0.0.1:7891/mcp).
        no_mcp: If True, disable MCP tool calls.
        max_turns: Maximum number of agent turns (prompt + response pairs).
        cwd: Working directory for shell commands.
        api_base: LLM API base URL (overrides HIVE_API_BASE env var).
        model: Model name (overrides HIVE_MODEL env var).
        api_key: API key for authentication (overrides HIVE_API_KEY env var).
        temperature: Sampling temperature 0.0-2.0 (overrides HIVE_TEMPERATURE).
        max_tokens: Max response tokens (overrides HIVE_MAX_TOKENS).

    Returns:
        Dict with ok/exit_code/stdout/stderr/result compatible with existing
        log consumers that parse the harness stream-json output.
    """
    mcp_url = mcp_url or os.environ.get("MCP_URL", "http://127.0.0.1:7891/mcp")
    company_dir = os.environ.get("COMPANY_DIR", os.path.join(cwd or ".", ".company")) if cwd else os.environ.get("COMPANY_DIR", "./.company")

    # Build conversation history
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]

    num_turns = 0
    total_cost_usd = 0.0
    total_actions = 0  # C2: every action ever executed (the result event's num_actions)
    # G1: set when the endpoint dies AFTER real work happened — the run
    # must end as a FAILURE (is_error / exit 1 / subtype llm-unavailable),
    # never as a clean "final" answer over partial work.
    midloop_llm_error = None
    assistant_text = ""
    start_time = datetime.now(timezone.utc)
    # G4: sandbox accounting for the result event (blocks pre-execution,
    # flagged mutations post-execution).
    sandbox_blocked = 0
    sandbox_violations = 0
    # I2 (IT-0003, field run 2026-12-13): consecutive zero-action parse
    # failures — the CEO burned 35 of its 50 turns on PARSE_CORRECTION
    # round-trips and died subtype "max-turns", an opaque verdict for a
    # format problem. PARSE_LOOP_LIMIT consecutive such turns abort the
    # run as subtype "parse-loop" (is_error, exit 1) with the diagnosis
    # named in the result. ANY real action execution resets the streak.
    consecutive_parse_failures = 0

    while num_turns < max_turns:
        # Call the LLM
        llm_result = call_llm_api(
            messages,
            api_base=api_base or os.environ.get("HIVE_API_BASE"),
            model=model or os.environ.get("HIVE_MODEL"),
            api_key=api_key or os.environ.get("HIVE_API_KEY"),
            temperature=temperature,
            max_tokens=max_tokens,
            provider=provider,
            api_style=api_style,
        )

        if not llm_result.get("ok"):
            if num_turns == 0:
                # B.4: fail fast — the endpoint is missing or unreachable
                # before any work has happened; don't finish "successfully"
                # with an apology. The error already names the provider,
                # the base URL, and the status/body.
                end_time = datetime.now(timezone.utc)
                return {
                    "type": "result",
                    "is_error": True,
                    "subtype": "llm-unavailable",
                    "num_turns": 0,
                    "num_actions": 0,
                    "sandbox_blocked": 0,
                    "sandbox_violations": 0,
                    "duration_ms": int((end_time - start_time).total_seconds() * 1000),
                    "total_cost_usd": 0.0,
                    "result": f"LLM unavailable: {llm_result.get('error', 'unknown error')}",
                }
            # Mid-loop failure — report it and stop. G1 (overnight run
            # 2026-12-12: vp-it died mid-round when the LLM server dropped
            # and the run still ended subtype "final", exit 0): an endpoint
            # death after real work must produce the SAME verdict the
            # turn-0 path returns — is_error, exit 1, subtype
            # "llm-unavailable" (the subtype the F10 outage breaker and
            # the note-failure detection key on).
            midloop_llm_error = llm_result.get("error", "Unknown")
            messages.append({"role": "assistant", "content": f"Error: {midloop_llm_error}. Cannot proceed without an LLM backend."})
            break

        assistant_text = llm_result["content"]
        total_cost_usd += llm_result.get("usage", {}).get("total_cost_usd", 0.0)

        # B2: per-call usage entry (caller = HIVE_AGENT identity, mode =
        # agent conversation) — the data `hive llm stats`/`tail` read.
        _log_llm_usage(
            company_dir, os.environ.get("HIVE_AGENT", "harness"), "agent",
            llm_result.get("model", ""), num_turns + 1,
            llm_result.get("usage", {}), assistant_text)

        # C.1: stream-json event for this turn — agent-spawn tees the
        # harness stdout to .company/logs/streams/<id>.jsonl and the
        # dashboard replays these per spawn (assistant text + tool events).
        print(json.dumps({"type": "assistant", "turn": num_turns + 1,
                          "text": assistant_text}))

        # Parse the assistant's response for bash: and mcp: blocks
        actions = parse_actions(assistant_text, no_mcp=no_mcp, mcp_url=mcp_url, cwd=cwd, company_dir=company_dir)

        if not actions:
            # C2: an unparseable NEAR-MISS is fed back, never a success.
            # The turn tried to emit a command (tool_call-style wrapper,
            # function= line, or a bash:/mcp: line in a malformed fence)
            # but parse_actions read nothing — ending the run here is the
            # live-run failure ("successful final answer" with zero
            # actions executed). Append the correction and keep going.
            if _near_miss_command_intent(assistant_text):
                print(json.dumps({"type": "parse-warning",
                                  "turn": num_turns + 1,
                                  "text": assistant_text[:500]}))
                messages.append({"role": "assistant", "content": assistant_text})
                messages.append({"role": "user", "content": PARSE_CORRECTION})
                num_turns += 1
                # I2: a zero-action correction round-trip counts toward
                # the parse-loop breaker.
                consecutive_parse_failures += 1
                if consecutive_parse_failures >= PARSE_LOOP_LIMIT:
                    return _parse_loop_result(
                        num_turns, total_actions, total_cost_usd,
                        start_time, sandbox_blocked, sandbox_violations)
                continue
            # Genuinely no command intent (plain prose) — final response.
            messages.append({"role": "assistant", "content": assistant_text})
            break

        # F4: honor an explicit exit signal. The stage prompts tell the
        # agent to "EXIT" when done and the system prompt says "exit
        # cleanly" — but a bare `exit 0` block used to run as a shell no-op
        # and just add another turn, so agents that followed the instruction
        # looped on exit/completion messages (field run 2026-11-06: vp-it
        # burned four extra LLM turns repeating "planning complete / exit 0").
        # Run the other blocks in this reply first, then end the run.
        exit_code = None
        actionable = []
        for action in actions:
            if action["type"] == "bash" and exit_code is None:
                ec = _exit_signal(action["command"])
                if ec is not None:
                    exit_code = ec
                    continue
            actionable.append(action)

        # Execute all actions and collect results
        action_results = []
        for action in actionable:
            if action["type"] == "bash":
                print(json.dumps({"type": "tool_use", "tool": "bash",
                                  "args": {"command": action["command"]}}))
                result = run_shell_command(action["command"], cwd=cwd,
                                           company_dir=company_dir)
                out = f"```\n{result['stdout']}\n```"
                if not result['ok']:
                    out += f"\nError: {result['stderr'].strip()}"
                if result.get("sandbox_blocked"):
                    sandbox_blocked += 1
                mutated = result.get("company_mutated") or []
                # 0.23: a mutation made while the command invokes a script
                # under the install's lib/tools is the sanctioned write
                # channel (SANCTIONED_SCRIPT_RE) — reported, never flagged.
                sanctioned = bool(result.get("company_write_sanctioned"))
                if mutated:
                    if sanctioned:
                        out += ("\nNote: this command wrote .company state "
                                "(" + ", ".join(mutated[:10])
                                + ") via the script tools — the sanctioned "
                                "write channel; the change stands.")
                    else:
                        sandbox_violations += 1
                        out += ("\nSANDBOX VIOLATION: this command modified "
                                ".company live state (" + ", ".join(mutated[:10])
                                + ") — .company is written ONLY through MCP "
                                "tools / script tools; the change is not rolled "
                                "back. Flag this in your final message.")
                install_mutated = result.get("install_mutated") or []
                if install_mutated:
                    # F2: the install is read-only from the agent side —
                    # there is no sanctioned channel that writes it.
                    sandbox_violations += 1
                    out += ("\nSANDBOX VIOLATION: this command modified the "
                            "hive install (" + ", ".join(install_mutated[:10])
                            + ") — the install is read-only from the agent "
                            "side; the change is not rolled back. Do not "
                            "modify the install; flag this in your final "
                            "message.")
                action_results.append(out)
                print(json.dumps({"type": "tool_result", "tool": "bash",
                                  "ok": bool(result.get("ok")),
                                  "sandbox_violation": bool(
                                      (mutated and not sanctioned)
                                      or install_mutated),
                                  "response": out[:8000]}))
            elif action["type"] == "mcp":
                tool_name = action["name"]
                tool_args = action["args"]
                print(json.dumps({"type": "tool_use", "tool": tool_name,
                                  "args": tool_args}))
                result = call_mcp_tool(mcp_url, tool_name, tool_args)
                response_text = result.get("response", str(result))
                if not result.get("ok"):
                    response_text = f"Error: {result.get('error', 'Unknown')}"
                action_results.append(f"MCP tool '{tool_name}' returned: {response_text}")
                print(json.dumps({"type": "tool_result", "tool": tool_name,
                                  "ok": bool(result.get("ok")),
                                  "response": response_text[:8000]}))
            elif action["type"] == "mcp-parse-failed":
                # G2: the block did not parse — never call the tool with
                # silently truncated args. Emit the warning and feed the
                # model a correction INSTEAD of a tool result; the call
                # never reached the server.
                print(json.dumps({"type": "parse-warning",
                                  "turn": num_turns + 1,
                                  "reason": action.get("reason", ""),
                                  "text": action.get("raw", "")[:500]}))
                action_results.append(
                    "MCP call NOT executed — the block failed to parse ("
                    + action.get("reason", "unknown")
                    + "). Nothing in it ran. Re-issue it in exactly this "
                    'form:\n```mcp\ntool_name(arg=value, '
                    'arg2="value with, commas")\n```')

        # G3 (overnight run 2026-12-12: vp-it's turns mixed ```mcp blocks
        # with < tool_call>-style markup; the markup portion was dropped
        # in silence and the run continued as if those calls had run):
        # near-miss markup ALONGSIDE real actions means part of the reply
        # was discarded — say so, or the model plans on calls that never
        # happened. Zero-action turns with markup are handled by C2 above.
        # I1: the near-miss probe runs on the text minus the tool_call XML
        # blocks parse_actions just accepted — well-formed markup is no
        # longer "dropped", and only genuinely unreadable markup earns
        # the note.
        if _near_miss_command_intent(
                _strip_tool_call_xml(assistant_text, no_mcp=no_mcp)):
            print(json.dumps({"type": "parse-warning",
                              "turn": num_turns + 1,
                              "reason": "dropped-markup-in-mixed-turn",
                              "text": assistant_text[:500]}))
            action_results.append(
                "NOTE: part of your last reply used tool-call-style markup "
                "the harness cannot parse — any calls inside it did NOT "
                "execute; only the fenced ```bash / ```mcp blocks ran. "
                "Re-issue any intended call from the dropped markup in the "
                "canonical fence form.")

        # I2: a turn that executed NOTHING but fed back parse-failure
        # corrections (mcp-parse-failed sentinels) counts toward the
        # breaker too; any real execution resets the streak.
        if any(a["type"] in ("bash", "mcp") for a in actionable):
            consecutive_parse_failures = 0
        elif any(a["type"] == "mcp-parse-failed" for a in actions):
            consecutive_parse_failures += 1
            if consecutive_parse_failures >= PARSE_LOOP_LIMIT:
                return _parse_loop_result(
                    num_turns, total_actions, total_cost_usd,
                    start_time, sandbox_blocked, sandbox_violations)

        if exit_code is not None:
            print(json.dumps({"type": "tool_use", "tool": "bash",
                              "args": {"command": f"exit {exit_code}"}}))
            print(json.dumps({"type": "tool_result", "tool": "bash",
                              "ok": exit_code == 0,
                              "response": f"agent exit {exit_code} — ending run"}))
            messages.append({"role": "assistant", "content": assistant_text})
            total_actions += len(actionable)
            num_turns += 1
            end_time = datetime.now(timezone.utc)
            # F1 (overnight run 2026-12-12): a sandbox BLOCK is a policy
            # refusal the agent was told about and can work around (sed /
            # awk / rm probes are routine) — it must NEVER fail the run on
            # its own. Only a flagged .company mutation (an unauthorized
            # write), a non-zero agent exit, or max-turn exhaustion is an
            # error. Before this fix any blocked command poisoned the
            # verdict: completed runs exited 1 and the runner bounced
            # ~30 finished tickets overnight.
            sandbox_hit = sandbox_blocked or sandbox_violations
            note = (f" [sandbox: {sandbox_blocked} blocked, "
                    f"{sandbox_violations} flagged mutations]"
                    if sandbox_hit else "")
            violated = sandbox_violations > 0
            return {
                "type": "result",
                "is_error": bool(exit_code != 0 or violated),
                "subtype": ("final" if exit_code == 0 and not violated
                            else "sandbox-violation" if violated
                            else "agent-exit-error"),
                "num_turns": num_turns,
                "num_actions": total_actions,
                "sandbox_blocked": sandbox_blocked,
                "sandbox_violations": sandbox_violations,
                "duration_ms": int((end_time - start_time).total_seconds() * 1000),
                "total_cost_usd": total_cost_usd,
                "result": (f"agent exited with code {exit_code}{note}"
                           if exit_code != 0
                           else assistant_text + note),
            }

        # Append action results as user message for the next turn
        combined = "\n\n".join(action_results)
        messages.append({"role": "assistant", "content": assistant_text})
        messages.append({"role": "user", "content": f"Action results:\n{combined}\n\nContinue or finish your work."})

        total_actions += len(actionable)  # C2: the result event reports this
        num_turns += 1

    # Build result event compatible with existing log consumers
    end_time = datetime.now(timezone.utc)
    duration_ms = int((end_time - start_time).total_seconds() * 1000)

    if midloop_llm_error is not None:
        # G1: mid-loop endpoint death — an error verdict, checked FIRST so
        # a partial run is never labeled "final" (and main() exits 1, so
        # agent-spawn's failure propagation and the F10 breaker see it).
        return {
            "type": "result",
            "is_error": True,
            "subtype": "llm-unavailable",
            "num_turns": num_turns,
            "num_actions": total_actions,
            "sandbox_blocked": sandbox_blocked,
            "sandbox_violations": sandbox_violations,
            "duration_ms": duration_ms,
            "total_cost_usd": total_cost_usd,
            "result": (f"LLM unavailable after {num_turns} turn(s) of real "
                       f"work: {midloop_llm_error}"),
        }

    # F1: max-turn exhaustion and flagged violations are errors; blocks
    # alone are not. Subtype honesty: "max-turns" is its own outcome — the
    # 0.24 logs labeled exhaustion "sandbox-violation" (whenever any block
    # had occurred) or "final", so consumers could not tell the failure
    # modes apart.
    maxed = num_turns >= max_turns
    violated = sandbox_violations > 0
    sandbox_hit = sandbox_blocked or sandbox_violations
    note = (f" [sandbox: {sandbox_blocked} blocked, "
            f"{sandbox_violations} flagged mutations]" if sandbox_hit else "")
    return {
        "type": "result",
        "is_error": bool(maxed or violated),
        "subtype": ("max-turns" if maxed
                    else "sandbox-violation" if violated
                    else "final"),
        "num_turns": num_turns,
        # C2: how many actions the run actually executed. "completed
        # successfully with zero actions executed" (the live-run failure)
        # is now checkable by any reader of the stream.
        "num_actions": total_actions,
        "sandbox_blocked": sandbox_blocked,
        "sandbox_violations": sandbox_violations,
        "duration_ms": duration_ms,
        "total_cost_usd": total_cost_usd,
        "result": ((assistant_text if num_turns < max_turns
                    else f"Reached max turns ({max_turns}) without completing.")
                   + note),
    }


def _strip_keyword_line(cmd: str) -> str:
    """A standard fence whose first line repeats the keyword
    ('````bash` fence, then a 'bash:' line) must not hand the shell a
    literal 'bash:' token — drop the repeated keyword."""
    m = re.match(r'^(?:bash|mcp):\s*(.*)$', cmd, re.DOTALL)
    return (m.group(1).strip() if m else cmd)


# ---------------------------------------------------------------------------
# I1 (field run 2026-12-13): tool-call XML — the fourth accepted block form
# ---------------------------------------------------------------------------
# Qwen-family GGUF models served by llama-server serialize tool calls as
# tool_call-style XML even after the PARSE_CORRECTION nudge — the fresh
# company's CEO burned 35 of its 50 turns on parse-warning round-trips and
# died at max-turns with no plan, because the model kept flipping between
# the accepted fence form and this block (spaces inside the tag punctuation
# are the model's own spelling; both spaced and glued variants match):
#
#   < tool_call>
#   < function=bash>
#   <parameter=echo hi>
#   < /parameter>
#   < /function>
#   < /tool_call>
#
# The harness already treats this markup as command INTENT
# (_near_miss_command_intent) — I1 makes it also command OUTPUT: a
# well-formed block parses into a real action instead of a warning
# round-trip. The lenient contract matches the fence forms: the payload is
# whatever sits between the <parameter= opening (or the function tag, when
# the parameter tag is missing) and the first closing tag; a block with no
# closing tag at all stays a near-miss and is fed back by the correction
# path.
# The closing sequence: the first closer ends the payload, and any run of
# further closers (< /function>, < /tool_call>, …) is consumed with it —
# otherwise the wrapper's leftovers survive the strip and re-trip the
# near-miss detector on a block that fully parsed.
_TOOL_CALL_CLOSER = r'<\s*/\s*(?:parameter|function|tool_call)\s*>'
_TOOL_CALL_BODY_CLOSE = _TOOL_CALL_CLOSER + r'(?:\s*' + _TOOL_CALL_CLOSER + r')*'
# J3 (field run 2026-12-14): a glued block may close with a bare ``` line
# — VP-it opened '< tool_call>bash' and closed with ```, mixing the XML
# opener with a fence closer. The ``` must START a line (a mid-line ```
# is prose/inline code) and the lookahead keeps a language tag (```bash)
# from counting as a closer.
_TOOL_CALL_FENCE_CLOSE = r'\n[ \t]*```[ \t]*(?![A-Za-z])'
_TOOL_CALL_BODY_CLOSE_OR_FENCE = (
    r'(?:' + _TOOL_CALL_BODY_CLOSE + r'|' + _TOOL_CALL_FENCE_CLOSE + r')')
_TOOL_CALL_WRAPPER_OPEN = r'(?:<\s*tool_call\s*>\s*)?'
_TOOL_CALL_PARAM_OPEN = r'(?:<\s*parameter\s*=\s*)?'

# J3: two openers. (a) GLUED — the tool name straight onto the wrapper
# with no function tag at all ('< tool_call>bash', VP-it ×20). (b)
# FUNCTION-TAG — '=' and the terminator now optional: the field also
# produced '<functionbash' (no =, no >) and '<function=bash:'.
_TOOL_CALL_BASH_RX = re.compile(
    r'(?:'
    r'<\s*tool_call\s*>\s*bash\b\s*[:>]?'
    r'|'
    r'(?:<\s*tool_call\s*>\s*)?<\s*function\s*=?\s*bash\b\s*[:>]?'
    r')'
    r'\s*'
    + _TOOL_CALL_PARAM_OPEN
    + r'(.*?)'
    + _TOOL_CALL_BODY_CLOSE_OR_FENCE,
    re.DOTALL | re.IGNORECASE)

# An MCP-shaped block: any function= name other than bash. The payload is
# the same tool_name(args) argument string the mcp fences carry (or a JSON
# object), so it routes through _append_mcp_action unchanged.
# J3: the glued opener for the generic 'mcp' name ('< tool_call>mcp>',
# VP-it ×3) — group(1) only exists in the function-tag branch, so a
# glued match has group(1) None and the dispatch loop defaults it to
# 'mcp' (which J2 then unwraps against the payload-as-call).
_TOOL_CALL_MCP_RX = re.compile(
    r'(?:'
    r'<\s*tool_call\s*>\s*mcp\b\s*>?'
    r'|'
    r'(?:<\s*tool_call\s*>\s*)?'
    r'<\s*function\s*=\s*(?!bash\b)([A-Za-z_][\w-]*)\s*[:>]?'
    r')'
    r'\s*'
    + _TOOL_CALL_PARAM_OPEN
    + r'(.*?)'
    + _TOOL_CALL_BODY_CLOSE_OR_FENCE,
    re.DOTALL)

# ---------------------------------------------------------------------------
# K2 (field run 2026-12-14, vp-it ×2): the model writes an MCP call as a
# MULTI-SEGMENT LABEL BLOCK under a GENERIC < function=mcp> wrapper — the
# real tool name as the first < parameter=NAME> label, the first argument
# as a bare k=v line, the remaining arguments as further labels:
#
#   < tool_call>
#   < function=mcp>
#   < parameter=ticket_create>
#   dept=it
#   < /parameter>
#   <parameter=type=infrastructure
#   < /parameter>
#   ...
#   < /function>
#   < /tool_call>
#
# The single-segment capture (payload up to the FIRST < /parameter>)
# collapsed the whole call to mcp(dept=it) -> 'Unknown tool: mcp' twice,
# and the ticket's title/description/work_kind were lost. J2's
# payload-as-call unwrap does not cover this shape (no name(args) form),
# so when the wrapper name is the generic 'mcp' the label region is
# rebuilt into the real call. The parse branch and the strip pass share
# _mcp_label_region, so a block K2 parsed is never ALSO reported as
# dropped markup (G3).
# ---------------------------------------------------------------------------
_MCP_OPEN_ANY_RX = re.compile(
    r'(?:<\s*tool_call\s*>\s*)?'
    r'(?:<\s*function\s*=\s*mcp\b|<\s*tool_call\s*>\s*mcp\b)'
    r'\s*[:>]?\s*',
    re.IGNORECASE)
_MCP_REGION_STOP_RX = re.compile(
    r'<\s*/\s*tool_call\s*>|<\s*function\s*=|<\s*tool_call\s*>',
    re.IGNORECASE)
_MCP_LABEL_RX = re.compile(
    r'<\s*parameter\s*=\s*([A-Za-z_][\w.-]*)', re.IGNORECASE)
_MCP_CLOSE_TAGS_RX = re.compile(
    r'<\s*/\s*(?:parameter|function|tool_call)\s*>', re.IGNORECASE)
_MCP_TAIL_CLOSE_RX = re.compile(
    r'\s*<\s*/\s*(?:function|tool_call)\s*>', re.IGNORECASE)


def _mcp_label_region(text: str, pos: int):
    """(region, labels) for the generic-mcp block opening at pos, or None.

    The region runs from after the opener to the block's own closer —
    first < /tool_call>, the next opener, or end of text. labels are the
    < parameter=NAME> matches inside it. None when there is no generic
    opener at pos, or no labels follow it (J2's payload-as-call form and
    the plain fallback stay theirs), or the first label is 'mcp' itself
    (the wrapper talking to itself — the old failure, not a rescue)."""
    om = _MCP_OPEN_ANY_RX.match(text, pos)
    if om is None:
        return None
    rest = text[om.end():]
    stop = _MCP_REGION_STOP_RX.search(rest)
    region = rest[:stop.start()] if stop else rest
    labels = list(_MCP_LABEL_RX.finditer(region))
    if not labels or labels[0].group(1).lower() == "mcp":
        return None
    return region, labels


def _k2_scalar(value: str):
    """One argument body -> scalar: strip whitespace and surrounding
    quotes, then try JSON (the same treatment _append_mcp_action gives
    key=value values). M-md: the RAW quoted form is tried second so the
    backslash escape pairs inside quoted strings decode."""
    raw = value.strip()
    stripped = raw.strip('"').strip("'")
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return stripped


def _mcp_label_action(text: str, pos: int):
    """(position, action) for a multi-label generic-mcp block, or None.

    First label = the tool name; a bare k=v first body is the first
    argument (the model rode it on the tool-name segment; comma-separated
    k=v lists are accepted too). Further labels become arguments keyed by
    their label. A non-empty first body that is NOT k=v is ambiguous
    prose — return None and let the existing fallback (and its parse
    warning) handle the block as before: K2 never invents arguments."""
    found = _mcp_label_region(text, pos)
    if found is None:
        return None
    region, labels = found
    tool = labels[0].group(1)
    args: dict = {}
    for i, lm in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else len(region)
        body = _MCP_CLOSE_TAGS_RX.sub(" ", region[lm.end():end]).strip()
        # One leading '>' is the parameter tag's closing bracket
        # (< parameter=title>, and the punctuated inline variant
        # < parameter=x>value — the same bracket _clean_tool_call_payload
        # strips off the trailing end); one leading '=' is a glued value
        # (<parameter=type=infrastructure). Neither is content.
        if body.startswith(">"):
            body = body[1:].strip()
        elif body.startswith("="):
            body = body[1:].strip()
        if not body:
            continue
        if i == 0:
            pairs = (_split_top_level_args(body) if "," in body
                     else [body])
            for pair in pairs:
                kv = re.match(r"^\s*([A-Za-z_][\w.-]*)\s*=(.*)$",
                              pair, re.DOTALL)
                if kv is None:
                    return None
                args[kv.group(1).strip()] = _k2_scalar(kv.group(2))
        else:
            args[lm.group(1)] = _k2_scalar(body)
    return (pos, {"type": "mcp", "name": _normalize_tool_name(tool),
                  "args": args})


def _blank_k2_regions(text: str) -> str:
    """Length-preserving blanking of every K2-parsable generic-mcp block
    (opener through its trailing closers) — the strip pass's mirror of
    the parse branch, so _near_miss_command_intent never sees markup K2
    already parsed. Closed fences are masked first (G2): XML inside a
    fence belongs to the fence parser alone."""
    scan = _mask_closed_fences(text)
    edits = []
    for om in _MCP_OPEN_ANY_RX.finditer(scan):
        found = _mcp_label_region(scan, om.start())
        if found is None:
            continue
        region, _labels = found
        end = om.end() + len(region)
        while True:  # swallow < /function>, < /tool_call> tail closers
            cm = _MCP_TAIL_CLOSE_RX.match(text, end)
            if cm is None:
                break
            end = cm.end()
        edits.append((om.start(), end))
    if not edits:
        return text
    chars = list(text)
    for start, end in edits:
        for i in range(start, min(end, len(chars))):
            chars[i] = " "
    return "".join(chars)


# Closed fence spans — the XML scan works on a copy with these blanked so
# markup INSIDE a fence belongs to the fence parser alone (G2 pins XML in
# an ```mcp fence to the mcp-parse-failed sentinel; double-parsing it
# would both invent a phantom tool call and break that contract).
_CLOSED_FENCE_RX = re.compile(r'```.*?```', re.DOTALL)


def _mask_closed_fences(text: str) -> str:
    """Blank every closed fence span (length-preserving, so positions of
    everything else stay aligned)."""
    def _blank(m):
        return re.sub(r'[^\n]', ' ', m.group(0))
    return _CLOSED_FENCE_RX.sub(_blank, text)


def _clean_tool_call_payload(payload: str) -> str:
    """Trim a captured tool_call payload: drop a stray '<parameter=' the
    optional open-tag group did not consume (defensive — the group eats
    the normal spelling), strip surrounding whitespace, and drop ONE
    trailing '>' — the closing bracket of models that punctuate the
    parameter tag (<parameter=CMD>). The field spelling leaves the
    payload un-punctuated, so the rule only ever fires on the punctuated
    variant; a command whose payload genuinely ends in a bare '>' is not
    valid shell anyway."""
    payload = re.sub(r'^\s*<\s*parameter\s*=\s*', '', payload)
    payload = payload.strip()
    # J1 (field run 2026-12-14): the model sometimes writes the
    # parameter tag with a NAME instead of the payload — < parameter=command>,
    # < parameter=bash> — and puts the command on the FOLLOWING line, so the
    # capture starts with a bare 'WORD>' line. Such a line is never valid
    # shell (a redirect with no target), so dropping it — only when real
    # content follows — repairs the command. The punctuated single-line
    # variant (< parameter=CMD>) has no newline after CMD> and is untouched.
    while True:
        m = re.match(r'^[A-Za-z_][\w.-]*>[ \t]*\n', payload)
        if not m:
            break
        rest = payload[m.end():].strip()
        if not rest:
            break
        payload = rest
    if payload.endswith('>'):
        payload = payload[:-1].rstrip()
    return payload


def _tool_call_xml_actions(text: str, no_mcp: bool = False) -> list:
    """[(position, action), ...] for every well-formed tool_call XML block
    in text. Closed fences are masked first — see _CLOSED_FENCE_RX."""
    scan = _mask_closed_fences(text)
    out = []
    for m in _TOOL_CALL_BASH_RX.finditer(scan):
        cmd = _clean_tool_call_payload(m.group(1))
        if cmd:
            out.append((m.start(), {"type": "bash", "command": cmd}))
    if not no_mcp:
        for m in _TOOL_CALL_MCP_RX.finditer(scan):
            name = _normalize_tool_name(m.group(1) or "mcp")
            payload = _clean_tool_call_payload(m.group(2))
            # K2 (before the empty-payload skip): a multi-label region
            # can have an empty FIRST segment yet still carry the whole
            # call in later labels. Only the generic 'mcp' wrapper takes
            # this path; every other name and the JSON / payload-as-call
            # forms are untouched (their regions carry no labels).
            if name.lower() == "mcp":
                built = _mcp_label_action(scan, m.start())
                if built is not None:
                    out.append(built)
                    continue
            if not payload:
                continue
            args = None
            if payload.startswith("{"):
                try:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        args = parsed
                except (json.JSONDecodeError, ValueError):
                    args = None
            if args is not None:
                out.append((m.start(),
                            {"type": "mcp", "name": name, "args": args}))
                continue
            # J2 (field run 2026-12-14): the model sometimes writes
            # < function=mcp> as a GENERIC wrapper and puts the real call
            # in the payload (<parameter=ticket_list(dept="rd")>).
            # Dispatching to a tool literally named 'mcp' burned 14 turns
            # on 'Unknown tool: mcp'; when the payload is itself a
            # name(args) call, the payload IS the call.
            if (name.lower() == "mcp"
                    and re.match(r"^\s*[A-Za-z_][\w-]*\s*\(", payload)):
                tmp = []
                _append_mcp_action(tmp, payload)
                for a in tmp:
                    out.append((m.start(), a))
                continue
            tmp = []
            _append_mcp_action(tmp, f"{name}({payload})")
            for a in tmp:
                out.append((m.start(), a))
    return out


def _strip_tool_call_xml(text: str, no_mcp: bool = False) -> str:
    """Remove the well-formed tool_call XML blocks parse_actions accepts,
    wrappers included, so near-miss detection only fires on markup the
    parser could NOT read. A turn whose every block parsed must not earn
    the G3 'dropped markup' note; a malformed block survives the strip
    and still counts as a near-miss."""
    out = _TOOL_CALL_BASH_RX.sub("", text)
    if not no_mcp:
        # K2: blank multi-label generic-mcp blocks BEFORE the
        # single-segment sub below — _TOOL_CALL_MCP_RX consumes only up
        # to the first < /parameter>, and the residual label segments
        # would earn G3's dropped-markup note even though the call
        # parsed and dispatched.
        out = _blank_k2_regions(out)
        out = _TOOL_CALL_MCP_RX.sub("", out)
    return out


def parse_actions(text: str, no_mcp: bool = False,
                  mcp_url: str | None = None, cwd: str | None = None,
                  company_dir: str | None = None) -> list[dict]:
    """Parse bash and mcp action blocks from agent output.

    Returns a list of action dicts:
      [{"type": "bash", "command": "..."}, ...]
      [{"type": "mcp", "name": "...", "args": {...}}, ...]

    Four block forms are accepted for bash and mcp. The first three are
    what SYSTEM_PROMPT documents (a prompt example the parser cannot read
    is a zero-action "success", the 2026-11-06 field-run failure):
      standard form:   the ```bash language-tagged fence — the form models
                       emit by default; every dropped CEO/VP/IC turn of the
                       field run used it
      fence-line form: the keyword glued to the fence (```bash:<cmd>```)
      bare-fence form: a lone fence, then a line starting with the keyword

    The fourth is the tool-call XML block (I1 — field run 2026-12-13, the
    Qwen/llama-server serialization models emit natively; NOT taught in
    the prompt, accepted because the correction nudge demonstrably does
    not retrain it): a < tool_call> wrapper around < function=bash> /
    < function=<tool_name>>, payload in <parameter=...> ... closers.

    Actions come back in DOCUMENT order across all forms (a turn may mix
    fences and XML blocks). Item 3: a bash command whose whole body is an
    mcp__<server>__name(args) call is routed to MCP (it used to run as a
    shell command and syntax-error) — the mcp__ shape is unambiguous, so
    no plain bash command is ever mis-routed.
    """
    positioned: list = []  # (start, action) — sorted into document order

    bash_fences = (
        r'```bash[ \t]*\n(.*?)\n?```',     # standard form (preferred)
        r'```bash:\s*(.+?)\s*```',          # fence-line form
        r'```\n[ \t]*bash:\s*(.*?)\s*```',  # bare-fence form
    )
    for rx in bash_fences:
        for match in re.finditer(rx, text, re.DOTALL):
            cmd = _strip_keyword_line(match.group(1).strip())
            if cmd:
                positioned.append((match.start(),
                                   {"type": "bash", "command": cmd}))

    # mcp blocks (only if MCP is enabled), the same three forms.
    if not no_mcp:
        mcp_fences = (
            r'```mcp[ \t]*\n(.*?)\n?```',
            r'```mcp:\s*(.+?)\s*```',
            r'```\n[ \t]*mcp:\s*(.*?)\s*```',
        )
        for rx in mcp_fences:
            for match in re.finditer(rx, text, re.DOTALL):
                block = _strip_keyword_line(match.group(1).strip())
                if block:
                    tmp = []
                    _append_mcp_action(tmp, block)
                    for a in tmp:
                        positioned.append((match.start(), a))

    # I1: tool_call XML blocks (bash + mcp shapes), fence interiors masked.
    positioned.extend(_tool_call_xml_actions(text, no_mcp=no_mcp))

    positioned.sort(key=lambda pair: pair[0])
    actions = [a for _, a in positioned]

    # Item 3: an MCP call typed INSIDE a bash block — the field run's
    # ```bash: mcp__hive__ticket_get(dept="hr", ...)``` — used to run as a
    # shell command and die with '/bin/sh: syntax error near unexpected
    # token'. The mcp__<server>__name(args) shape is unambiguous (no shell
    # command starts with mcp__), so route it to MCP. Multi-command lines
    # (cd /x && mcp__...) and MCP-less runs stay bash.
    if not no_mcp:
        routed = []
        for a in actions:
            if (a["type"] == "bash"
                    and re.match(r'^\s*mcp__\w+__\w+\s*\(.*\)\s*$',
                                 a["command"], re.DOTALL)):
                tmp = []
                _append_mcp_action(tmp, a["command"].strip())
                routed.extend(tmp)
            else:
                routed.append(a)
        actions = routed

    return actions


def _normalize_tool_name(name: str) -> str:
    """Item 2: strip a client-side mcp__<server>__ prefix.

    The MCP server registers PLAIN tool names (ticket_get, ticket_create,
    ...), but the agent prompts historically taught the mcp__hive__-prefixed
    spelling and models still emit it — each prefixed call failed at the
    server with 'Unknown tool: mcp__hive__...' and burned the spawn's first
    turn. Prompts are de-prefixed (same change); this normalizes whatever
    slips through as defense in depth."""
    return re.sub(r'^mcp__[A-Za-z0-9_-]+__', '', name)


def _split_top_level_args(args_str: str) -> list[str]:
    """G2: split a key=value argument string on commas that sit OUTSIDE
    quotes and brackets, so description="alpha, beta" stays ONE pair
    (the old plain split cut it mid-value and called the tool with
    silently truncated args). An unterminated quote swallows the rest —
    the caller validates the fragments either way."""
    pairs: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    depth = 0
    for ch in args_str:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            pairs.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    pairs.append("".join(buf))
    return pairs


def _append_mcp_action(actions: list, mcp_block: str) -> None:
    """Parse one tool_name(args) call from an mcp: block and append it to
    actions (shared by all three block forms — C1 / item 1). A prefixed
    name (mcp__hive__tool) is normalized to the plain registered name
    (item 2). G2: a block that yields no parsable call appends an
    "mcp-parse-failed" sentinel instead of vanishing — the run loop feeds
    the model a correction, never a silent drop."""
    block = mcp_block.strip()
    if not block:
        return
    # Parse tool_name(args)
    mcp_match = re.match(r'(\w+)\((.*)\)', mcp_block)
    if not mcp_match:
        # G2 (overnight run 2026-12-12: FINANCE-0002's turns carried
        # < tool_call>-style XML inside mcp fences — the regex matched
        # nothing and the call vanished in silence).
        actions.append({"type": "mcp-parse-failed",
                        "raw": block[:200],
                        "reason": "no tool_name(args) call found in block"})
        return
    name = _normalize_tool_name(mcp_match.group(1))
    args_str = mcp_match.group(2)
    try:
        args = json.loads("{" + args_str + "}")
    except json.JSONDecodeError:
        # Try to parse as key=value pairs (top-level commas only — G2).
        args = {}
        bad: list[str] = []
        for pair in _split_top_level_args(args_str):
            pair = pair.strip()
            if not pair:
                continue
            if "=" not in pair:
                bad.append(pair)
                continue
            k, v = pair.split("=", 1)
            k = k.strip().strip('"').strip("'")
            raw = v.strip()
            stripped = raw.strip('"').strip("'")
            # M-md (2026-12-14): try JSON on the STRIPPED value first (the
            # historical order — bare numbers, bools, JSON structures),
            # then on the RAW quoted value: json.loads on a quoted string
            # decodes the backslash escape pairs inside it. Strip-quotes-
            # first alone could never decode them — quoted messages
            # reached the store with literal backslash-n (the chat-blob
            # report; the dashboard renderer normalizes legacy rows, this
            # fixes new writes at the source).
            try:
                v = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                try:
                    v = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    v = stripped
            args[k] = v
        if bad:
            # A fragment that is not key=value means the block did not
            # parse — NEVER call the tool with silently truncated args.
            actions.append({"type": "mcp-parse-failed",
                            "raw": block[:200],
                            "reason": "unparseable argument fragment(s): "
                                      + ", ".join(bad)[:120]})
            return
    actions.append({"type": "mcp", "name": name, "args": args})


# ---------------------------------------------------------------------------
# C2: near-miss command detection
# ---------------------------------------------------------------------------

# The corrective user message fed back when a turn tried to emit a command
# but parse_actions could not read it (C2). It shows the parser's own
# accepted forms so the model can self-correct on the next turn.
PARSE_CORRECTION = (
    "I could not parse that command. Use exactly this form — the standard "
    "fenced block, nothing else in it:\n"
    "```bash\n<your command>\n```\n"
    "or, for MCP tools:\n"
    "```mcp\ntool_name(arg=value, arg2=value2)\n```\n"
    "(The keyword-glued ```bash: <cmd>``` and bare-fence-with-keyword "
    "spellings also work. Tool-call XML blocks — a < tool_call> wrapper "
    "around < function=bash> / < function=<tool_name>> with the payload "
    "in < parameter=...> — are accepted too, but prefer the fence forms. "
    "Do not use any other markup: no function= lines, no JSON envelopes.) "
    "Retry the command now."
)


def _near_miss_command_intent(text: str) -> bool:
    """C2: does this turn look like a failed attempt to emit a command?

    True when the turn carries a near-miss marker — the model clearly
    intended a command, so 'zero parseable actions' must be fed back as a
    correction, never treated as a successful final answer (the live-run
    failure: a CEO turn whose only command sat in a broken tool-call
    wrapper ended the run 'successfully' with nothing executed):
      - tool_call-style wrappers — any tag spelling with spaces inside
        ('<tool call>', '</tool_call>', '<Tool-Call>'), the exact failure
        observed in the 0.10.0 field run;
      - a 'function=' line (broken tool-call serialization, e.g.
        'function=bash(command=...)');
      - a bash:/mcp: keyword line inside an UNCLOSED fence, or an
        unclosed standard fence (its ```bash/```mcp language tag after
        the last marker) — a well-formed fence parses (C1 / item 1), so
        only a malformed one (odd number of fence markers, keyword or
        language tag after the last one) lands here.
    A turn with genuinely no command intent (plain prose) must NOT match:
    it ends the run as a final answer.
    """
    if re.search(r'</?\s*/?\s*tool[ _-]?call', text, re.I):
        return True
    if re.search(r'(?m)^\s*function\s*=', text, re.I):
        return True
    if text.count('```') % 2 == 1:
        tail = text[text.rfind('```') + 3:]
        if re.search(r'(?m)^\s*(?:bash|mcp)\s*:', tail):
            return True
        # Unclosed STANDARD fence: the last marker is a ```bash/```mcp
        # language tag (item 1's form — the field run's dropped turns all
        # used it, so its malformed variant must be fed back too).
        if re.search(r'(?m)^\s*(?:bash|mcp)\s*$', tail):
            return True
    return False


# ---------------------------------------------------------------------------
# I2: the parse-loop circuit breaker (IT-0003, field run 2026-12-13)
# ---------------------------------------------------------------------------

# PARSE_CORRECTION alone does not retrain a model stuck on an unparseable
# tool-call spelling — the fresh company's CEO ate 35 consecutive
# correction round-trips and died subtype "max-turns", a verdict that
# hides the cause and burns ~10-15k tokens per dead turn. After
# PARSE_LOOP_LIMIT consecutive zero-action parse failures the run ends as
# subtype "parse-loop" (is_error, exit 1): fast, and named for the actual
# failure. I1 removed the dominant trigger (tool_call XML now parses),
# this is the safety net for whatever malformed spelling comes next.
# Deployment override: HIVE_PARSE_LOOP_LIMIT.
try:
    PARSE_LOOP_LIMIT = max(2, int(os.environ.get("HIVE_PARSE_LOOP_LIMIT", "8")))
except ValueError:
    PARSE_LOOP_LIMIT = 8


def _parse_loop_result(num_turns, total_actions, total_cost_usd,
                       start_time, sandbox_blocked, sandbox_violations):
    """I2: the result event for a breaker-tripped parse loop — same shape
    as the other verdicts, subtype names the failure mode."""
    end_time = datetime.now(timezone.utc)
    return {
        "type": "result",
        "is_error": True,
        "subtype": "parse-loop",
        "num_turns": num_turns,
        "num_actions": total_actions,
        "sandbox_blocked": sandbox_blocked,
        "sandbox_violations": sandbox_violations,
        "duration_ms": int((end_time - start_time).total_seconds() * 1000),
        "total_cost_usd": total_cost_usd,
        "result": (
            f"Parse loop: {PARSE_LOOP_LIMIT} consecutive turns emitted "
            "command markup the parser could not read (a PARSE_CORRECTION "
            "was fed back after each). Aborting so the failure is named "
            "instead of hiding behind a max-turns timeout (IT-0003). "
            "Check the stream's parse-warning events for the spelling the "
            "model is stuck on."),
    }


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def _run_selftest(resolved) -> int:
    """A2: the spawn path, probed for real — the exact pre-turn sequence a
    real agent runs (interpreter, LLM client import, provider resolution),
    one line per step with a final verdict. It never calls the LLM."""
    failures = 0
    root = Path(os.environ.get("HIVE_ROOT", "") or "")
    venv_py = root / "venv" / "bin" / "python" if root else None
    # agent-spawn.sh's `[ -x ... ]` test: a present-but-non-executable
    # venv python is NOT the spawn interpreter (spawn falls back to
    # python3 on PATH), so executable — not merely present — is the
    # contract (pathlib has no is_executable).
    expected = str(venv_py) if (venv_py is not None
                                and venv_py.is_file()
                                and os.access(str(venv_py), os.X_OK)) \
        else sys.executable
    ok = os.path.realpath(str(sys.executable)) == os.path.realpath(expected)
    if not ok:
        failures += 1
    print("[selftest] " + ("ok" if ok else "FAIL") + " interpreter: "
          + sys.executable + " (agent-spawn would pick " + expected + ")")
    if httpx is not None:
        print("[selftest] ok import httpx (LLM client module)")
    else:
        failures += 1
        print("[selftest] FAIL import httpx (LLM client module): "
              "No module named 'httpx'")
    if resolved is None:
        failures += 1
        print("[selftest] FAIL llm_providers.resolve: module not importable")
    elif resolved.is_configured:
        print("[selftest] ok llm_providers.resolve: provider="
              + str(resolved.provider) + " model=" + str(resolved.model)
              + " base=" + str(resolved.base_url or "(default)"))
    else:
        failures += 1
        print("[selftest] FAIL llm_providers.resolve: "
              + llm_providers.unconfigured_hint(hive_root=root))
    if failures:
        print("SELFTEST: FAIL — " + str(failures) + " step(s) failed")
        return 1
    print("SELFTEST: OK — spawn path healthy (no LLM call made)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agent-harness",
        description="Hive built-in agent harness for spawned agents.",
    )
    parser.add_argument("prompt", nargs="?", help="Prompt text (or read from stdin)")
    parser.add_argument("--no-mcp", action="store_true", help="Disable MCP tool calls")
    parser.add_argument("--mcp-url", default=None, help="MCP server URL")
    parser.add_argument("--max-turns", type=int, default=None,
                        help="Max conversation turns ([verification].max_turns "
                             "for verification agents, then [runtime].max_turns, then 50)")
    parser.add_argument("--cwd", default=None, help="Working directory")
    parser.add_argument("--api-base", default=None, help="LLM API base URL (overrides HIVE_API_BASE)")
    parser.add_argument("--model", default=None, help="Model name (overrides HIVE_MODEL)")
    parser.add_argument("--api-key", default=None, help="API key (overrides HIVE_API_KEY)")
    parser.add_argument("--temperature", type=float, default=None, help="Sampling temperature 0.0-2.0")
    parser.add_argument("--max-tokens", type=int, default=None, help="Max response tokens")
    parser.add_argument("--provider", default=None,
                        help="LLM provider name (openai, anthropic, groq, openrouter, "
                             "ollama, google, unsloth; overrides HIVE_PROVIDER/[llm].provider)")
    parser.add_argument("--selftest", action="store_true",
                        help="A2: probe the spawn path, no LLM call; exit 0/1")
    parser.add_argument("--api-style", dest="api_style", default=None,
                        help="Wire style override (openai, anthropic, gemini)")
    args = parser.parse_args()

    # A2: the spawn path probe short-circuits before any LLM work.
    if args.selftest:
        resolved = llm_providers.resolve()
        return _run_selftest(resolved)

    # One observable line per run so the resolved thinking level is
    # visible in the stream (the knob is per-role; operators need to see
    # which level a spawn actually got).
    _thinking = resolve_thinking()
    print(json.dumps({"type": "system", "event": "thinking-resolved",
                      "thinking": _thinking,
                      "agent": os.environ.get("HIVE_AGENT", "")}), flush=True)

    # Resolve LLM provider config: CLI args > HIVE_* env > [llm] config
    # > provider defaults (lib/core/llm_providers.py). Warnings go to
    # stderr; the result JSON on stdout is untouched.
    resolved = llm_providers.resolve()
    cli_explicit = bool(args.api_base)
    for _w in resolved.warnings:
        # CLI-provided --api-base/--model make the config explicit even
        # when env/config are silent — don't warn about that.
        if cli_explicit and "No LLM provider configured" in _w:
            continue
        print(f"[agent-harness] warning: {_w}", file=sys.stderr)
    if not args.api_base:
        args.api_base = resolved.base_url or None
    if not args.model:
        args.model = resolved.model or None
    if not args.api_key:
        args.api_key = resolved.api_key or None
    if not args.provider:
        args.provider = resolved.provider or None
    if not args.api_style:
        args.api_style = resolved.api_style or None

    # B.4: fail fast — if the effective config cannot call an LLM, exit
    # now (before any work happens) with one actionable line naming
    # what to set and where. CLI-provided base+model count as
    # configured even when env/config are silent.
    if not resolved.is_configured and not (args.api_base and args.model):
        missing = []
        if not (resolved.provider or args.provider):
            missing.append("HIVE_PROVIDER (one of: "
                           + ", ".join(sorted(llm_providers.PROVIDERS)) + ")")
        if not (resolved.model or args.model):
            missing.append("HIVE_MODEL")
        if not (resolved.base_url or args.api_base):
            missing.append("HIVE_API_BASE")
        if resolved.needs_key and not (resolved.api_key or args.api_key):
            missing.append("HIVE_API_KEY")
        what = " / ".join(missing) if missing else \
            "HIVE_PROVIDER, HIVE_MODEL, HIVE_API_BASE, HIVE_API_KEY"
        print("[agent-harness] error: no LLM provider configured — set "
              + what + " (env vars) or the [llm] section of "
              "~/.config/hive/config.toml — see share/docs/LLM-PROVIDERS.md",
              file=sys.stderr)
        # Keep the stream log's last line machine-readable (the
        # dashboard and log consumers parse it as the result event).
        print(json.dumps({
            "type": "result",
            "is_error": True,
            "subtype": "llm-not-configured",
            "num_turns": 0,
            "sandbox_blocked": 0,
            "sandbox_violations": 0,
            "duration_ms": 0,
            "total_cost_usd": 0.0,
            "result": f"No LLM provider configured — set {what}",
        }))
        return 2

    # Read prompt from arg or stdin
    if args.prompt:
        prompt = args.prompt
    else:
        prompt = sys.stdin.read()

    if not prompt.strip():
        print("Error: no prompt provided (stdin is empty)", file=sys.stderr)
        return 1

    # Set up signal handlers for clean shutdown.
    # E3: exit with the conventional signal code (128+N), NOT 0 — a spawn
    # killed by `hive stop` (group TERM, company-stop.sh) must reach
    # agent-spawn.sh's log as "killed", not as a completed run.
    def handle_signal(signum, frame):
        print(f"\n[agent-harness] Received signal {signum}, shutting down...", file=sys.stderr)
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # Run the agent
    result = run_agent(
        prompt=prompt,
        mcp_url=args.mcp_url,
        no_mcp=args.no_mcp,
        max_turns=_resolve_max_turns(args.max_turns),
        cwd=args.cwd,
        api_base=args.api_base,
        model=args.model,
        api_key=args.api_key,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        provider=args.provider,
        api_style=args.api_style,
    )

    if result.get("is_error"):
        # stderr first: the stream log's last line stays the JSON result
        # event (machine-readable for the dashboard and log consumers).
        print(f"[agent-harness] error: {result.get('result', 'failed')}",
              file=sys.stderr)

    # Output as JSON (stream-json format for log consumers)
    print(json.dumps(result))

    # F1: the result event carries no "ok" key — the old expression always
    # fell through to `not is_error`. Spell the contract out: the process
    # exit code IS the run verdict (0 = completed, 1 = error).
    return 1 if result.get("is_error") else 0


if __name__ == "__main__":
    sys.exit(main())
