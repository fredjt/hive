#!/usr/bin/env bash
# Security-audit tool detection for a worktree.
#
# Single source of truth for gate 6 (security-clean) in
# verification-gates.sh, kept separate so detection + install hints are
# testable without running the full gate suite.
#
# A missing tool is NOT a pass: the gate records status=skip with a
# detail that names the stack and what to install, so "never scanned"
# never reads like "scanned clean" on the dashboard.
#
# Usage:
#   security-audit.sh cmd  <worktree>   audit command, or empty if no tool
#   security-audit.sh hint <worktree>   what to install to enable the audit
#   security-audit.sh run  <worktree>   run the audit (0 clean, 1 findings,
#                                       2 nothing to run)
#   security-audit.sh hits              <audit report on stdin> -> count of
#                                       fail-worthy findings (bandit txt)
set -uo pipefail

ACTION="${1:-cmd}"
WT="${2:-.}"
qwt=$(printf '%q' "$WT")

stack() {
  if [ -f "$WT/package.json" ]; then
    echo "node"
  elif [ -f "$WT/pyproject.toml" ] || [ -f "$WT/requirements.txt" ]; then
    echo "python"
  elif [ -f "$WT/Cargo.toml" ]; then
    echo "rust"
  elif [ -f "$WT/go.mod" ]; then
    echo "go"
  else
    echo "unknown"
  fi
}

case "$ACTION" in
  cmd)
    case "$(stack)" in
      node)
        # npm must actually exist: echoing the command unconditionally
        # made the gate run a missing binary and FAIL with (usually
        # empty) output on boxes without npm — a SKIP is the honest
        # result there, same as the python/rust/go stacks below.
        command -v npm >/dev/null && echo "cd $qwt && npm audit --audit-level=high --silent"
        ;;
      python)
        if command -v bandit >/dev/null; then
          # NO 2>/dev/null here: the gate captures stdout+stderr into its
          # FAIL detail. Suppressing stderr turned a crashing bandit into
          # a blank 'FAIL security-clean:' — an un-actionable bounce (the
          # 2026-12-14 field run's IT-0001).
          echo "cd $qwt && bandit -r -f txt -ll ."  # single -ll: the duplicated flag crashes newer bandit builds (IndexError in severity parsing, seen on the 2026-12-17 field box)
        elif command -v pip-audit >/dev/null; then
          echo "cd $qwt && pip-audit --disable-pip"
        fi
        ;;
      rust)
        command -v cargo-audit >/dev/null && echo "cd $qwt && cargo audit --quiet"
        ;;
      go)
        command -v govulncheck >/dev/null && echo "cd $qwt && govulncheck ./..."
        ;;
    esac
    ;;
  hint)
    case "$(stack)" in
      node)
        echo "none - npm audit ships with npm"
        ;;
      python)
        echo "pip install bandit  (or: pip install pip-audit)"
        ;;
      rust)
        echo "cargo install cargo-audit"
        ;;
      go)
        echo "go install golang.org/x/vuln/cmd/govulncheck@latest"
        ;;
      *)
        echo "none - no recognizable project manifest (package.json, pyproject.toml, requirements.txt, Cargo.toml, go.mod)"
        ;;
    esac
    ;;
  hits)
    # Count fail-worthy findings from a bandit-style txt report on stdin.
    # Prints one integer: 0 when the report carries no severity summary
    # (other stacks: the audit's rc rules, behavior unchanged).
    #
    # Two field lessons are baked into this parser (2026-12-17/18 laptop):
    # 1. The report prints TWO metric blocks with the SAME labels —
    #    "Total issues (by severity):" and "Total issues (by confidence):
    #    " (bandit 1.9.4) — and that bandit build counts low-severity /
    #    high-confidence noise in the confidence block even when the
    #    results list is EMPTY. The naive whole-report grep this replaced
    #    matched the confidence block's phantom "High: 24" on a zero-issue
    #    tree, so security-clean bounced clean trees and no code ticket
    #    could complete. Scope the count to the severity block only.
    # 2. Only High/Undefined SEVERITY fails the gate — the gate's contract
    #    is "no high-severity vulnerabilities", and the original field
    #    motivation was a bandit build exiting 0 despite reporting
    #    "High: 4". Low/Medium severity report but pass: assert-heavy test
    #    code (B101) must not bounce tickets forever.
    awk '
      /Total issues \(by severity\):/ { inseg = 1; next }
      /Total issues \(by confidence\):/ { inseg = 0 }
      inseg && /^[[:space:]]*(Undefined|High):[[:space:]]*[1-9]/ { n++ }
      END { print n + 0 }
    '
    ;;
  run)
    CMD=$(bash "$0" cmd "$WT")
    if [ -z "$CMD" ]; then
      echo "security-audit: no security tool available for this stack (hint: $(bash "$0" hint "$WT"))" >&2
      exit 2
    fi
    bash -c "$CMD"
    ;;
  *)
    echo "Usage: security-audit.sh <cmd|hint|run> <worktree>  |  hits < report" >&2
    exit 1
    ;;
esac
