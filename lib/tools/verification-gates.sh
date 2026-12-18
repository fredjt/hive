#!/usr/bin/env bash
set -euo pipefail

# verification-gates.sh — Run deterministic quality gates against a single
# in-review ticket. Called synchronously by sprint-lifecycle.sh after the
# engineer exits and moves the ticket to in-review.
#
# THIS IS A GATE, NOT A SHORTCUT. Tickets that fail any gate are bounced
# back to in-progress with a comment explaining what failed.
#
# The ticket's WORK KIND (dept-helpers.sh work_kind_of: ticket field ->
# org-chart dept kind -> legacy name list) selects the gate set:
#
#   code (the default pipeline):
#   1. Worktree exists for the ticket
#   2. Branch has commits beyond main (work was actually done)
#   3. TDD order — first commit mentioning this ticket touches a test file
#   4. Tests EXIST for changed files (no untested code)
#   5. All tests pass (no failures, no errors)
#   6. Linter passes
#   7. Security audit clean
#
#   deliverable (0.23, no worktree is created for these tickets):
#   D1. deliverable-named  — the doer's 'Files written:' summary comment
#                            names at least one path
#   D2. deliverable-exists — every named path exists and is non-empty
#   D3. no-placeholders    — no incomplete marker, no empty section
#   D4. followup-scoped    — every named follow-up ticket exists
#
# A failed gate bounces the ticket to in-progress (the caller owns the
# bounce count and the per-ticket cap).
#
# Usage: verification-gates.sh <dept> <project-root> [--ticket <id>] [--quiet] [--wait]
#   --ticket <id>  Gate this specific in-review ticket (the lifecycle passes
#                  its own ticket). Without it, the first ticket in the
#                  dept's in-review dir is used (the 90s daemon).
#   --quiet        Accepted for compatibility with the daemon; output is
#                  captured by the caller either way.
#   --wait         Block on the per-ticket gate lock until a concurrent run
#                  finishes (lifecycle). Without it, a busy ticket is SKIPPED
#                  (exit 0) so the 90s daemon can retry on its next cycle.
#
# Return codes:
#   0 — all gates passed
#   1 — usage error (bad arguments)
#   2 — one or more gates failed (ticket bounced to in-progress)
#
# Configuration via env:
#   GATE_COVERAGE_MIN         - minimum coverage % for new code (default: 80)
#   GATE_REQUIRE_TESTS        - bounce tickets without test files (default: true)
#   GATE_REQUIRE_LINT         - bounce on lint failure (default: true)
#   GATE_REQUIRE_SECURITY     - bounce on security audit failure (default: true)
#   GATE_REQUIRE_COMMITS      - bounce if branch has no commits beyond main (default: true)

if [ $# -lt 2 ]; then
  echo "Usage: verification-gates.sh <dept> <project-root> [--ticket <id>] [--quiet]" >&2
  exit 1
fi

DEPT="$1"
PROJECT_ROOT="$(cd "$2" && pwd)"
GATE_TICKET=""
GATE_WAIT=0
shift 2
for arg in "$@"; do
  case "$arg" in
    --quiet) : ;;
    --wait) GATE_WAIT=1 ;;
    --ticket) : ;;           # its value arrives as the next bare arg
    --ticket=*) GATE_TICKET="${arg#--ticket=}" ;;
    -*) : ;;                 # unknown flag: ignore
    *) [ -z "$GATE_TICKET" ] && GATE_TICKET="$arg" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. "$SCRIPT_DIR/hive-state.sh"
COMPANY_DIR="$PROJECT_ROOT/.company"
export COMPANY_DIR

# Per-project gate configuration
GATES_CONFIG="$COMPANY_DIR/gates.json"
if [ -f "$GATES_CONFIG" ]; then
  GATE_REQUIRE_TESTS=$(jq -r '.require_tests   // true'  "$GATES_CONFIG" 2>/dev/null)
  GATE_REQUIRE_LINT=$(jq  -r '.require_lint    // true'  "$GATES_CONFIG" 2>/dev/null)
  GATE_REQUIRE_SECURITY=$(jq -r '.require_security // true' "$GATES_CONFIG" 2>/dev/null)
  GATE_REQUIRE_COMMITS=$(jq  -r '.require_commits  // true'  "$GATES_CONFIG" 2>/dev/null)
  GATE_COVERAGE_MIN=$(jq    -r '.coverage_min // 0'         "$GATES_CONFIG" 2>/dev/null)
  # has(), not `// true`: a jq `false // true` yields true — an explicit
  # require_deliverable_gates=false must reach the script as false.
  GATE_REQUIRE_DELIVERABLE=$(jq -r 'if has("require_deliverable_gates") then .require_deliverable_gates else true end' "$GATES_CONFIG" 2>/dev/null)
  # 0.23 W3: the deliverable placeholder-marker list (JSON array of
  # case-insensitive strings). Empty/absent → the built-in default.
  GATE_DELIVERABLE_MARKERS=$(jq -r \
    'if (.deliverable_markers? | type) == "array" and (.deliverable_markers | length) > 0
     then .deliverable_markers | join("|") else empty end' "$GATES_CONFIG" 2>/dev/null)
else
  GATE_REQUIRE_TESTS="${GATE_REQUIRE_TESTS:-true}"
  GATE_REQUIRE_LINT="${GATE_REQUIRE_LINT:-true}"
  GATE_REQUIRE_SECURITY="${GATE_REQUIRE_SECURITY:-true}"
  GATE_REQUIRE_COMMITS="${GATE_REQUIRE_COMMITS:-true}"
  GATE_COVERAGE_MIN="${GATE_COVERAGE_MIN:-0}"
  GATE_REQUIRE_DELIVERABLE="${GATE_REQUIRE_DELIVERABLE:-true}"
  GATE_DELIVERABLE_MARKERS="${GATE_DELIVERABLE_MARKERS:-}"
fi
GATE_REQUIRE_TESTS="${GATE_REQUIRE_TESTS_OVERRIDE:-$GATE_REQUIRE_TESTS}"
GATE_REQUIRE_LINT="${GATE_REQUIRE_LINT_OVERRIDE:-$GATE_REQUIRE_LINT}"
GATE_REQUIRE_SECURITY="${GATE_REQUIRE_SECURITY_OVERRIDE:-$GATE_REQUIRE_SECURITY}"
GATE_REQUIRE_COMMITS="${GATE_REQUIRE_COMMITS_OVERRIDE:-$GATE_REQUIRE_COMMITS}"
# 0.23 W3: the deliverable knobs follow the same convention. The marker
# list is a '|' -separated grep -E fragment (the built-in list contains
# no regex metacharacters; an override is responsible for its own escaping).
DEFAULT_DELIVERABLE_MARKERS="TBD|TODO|FIXME|PLACEHOLDER|more to come|to be determined"
[ -z "$GATE_DELIVERABLE_MARKERS" ] && GATE_DELIVERABLE_MARKERS="$DEFAULT_DELIVERABLE_MARKERS"
GATE_REQUIRE_DELIVERABLE="${GATE_REQUIRE_DELIVERABLE_OVERRIDE:-$GATE_REQUIRE_DELIVERABLE}"
GATE_DELIVERABLE_MARKERS="${GATE_DELIVERABLE_MARKERS_OVERRIDE:-$GATE_DELIVERABLE_MARKERS}"

source "$SCRIPT_DIR/ticket-paths.sh"
TICKET_DIR="$(ticket_dir "$DEPT")"

# ── Per-ticket gate output log ──────────────────────────────────────
# When GATE_LOG is set (by sprint-lifecycle.sh), redirect all output
# (stdout + stderr) to a per-ticket file so the dashboard can show
# gate run stdout/stderr via the "View" button.
if [ -n "${GATE_LOG:-}" ]; then
  mkdir -p "$(dirname "$GATE_LOG")"
  : > "$GATE_LOG"        # truncate: each gate run gets a fresh log
  exec 1>>"$GATE_LOG"
  exec 2>&1
fi

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] gates dept=$DEPT $*" >&2; }

log "starting gate run (strict=$GATE_REQUIRE_TESTS,$GATE_REQUIRE_LINT,$GATE_REQUIRE_SECURITY,$GATE_REQUIRE_COMMITS)"

# Detect project test framework.
#
# The returned string is executed via `bash -c`, so the worktree path is
# shell-quoted with printf %q — an unquoted $wt broke command parsing for
# any project path containing a space (cd failed → every ticket bounced
# on the tests-pass gate even though the tests themselves pass).
detect_test_cmd() {
  local wt="$1" qwt
  qwt=$(printf '%q' "$wt")
  if [ -f "$wt/package.json" ] && jq -e '.scripts.test' "$wt/package.json" >/dev/null 2>&1; then
    echo "npm test --silent --prefix $qwt -- --reporter=min"
  elif [ -f "$wt/pyproject.toml" ] || [ -f "$wt/pytest.ini" ] || [ -f "$wt/setup.cfg" ]; then
    echo "cd $qwt && pytest -q --tb=line"
  elif [ -f "$wt/Cargo.toml" ]; then
    echo "cd $qwt && cargo test --quiet"
  elif [ -f "$wt/go.mod" ]; then
    echo "cd $qwt && go test ./..."
  else
    echo ""
  fi
}

detect_lint_cmd() {
  local wt="$1" qwt
  qwt=$(printf '%q' "$wt")
  if [ -f "$wt/package.json" ] && jq -e '.scripts.lint' "$wt/package.json" >/dev/null 2>&1; then
    echo "npm run lint --silent --prefix $qwt"
  elif [ -f "$wt/pyproject.toml" ] && command -v ruff >/dev/null; then
    echo "cd $qwt && ruff check ."
  elif [ -f "$wt/Cargo.toml" ]; then
    echo "cd $qwt && cargo clippy --quiet -- -D warnings"
  elif [ -f "$wt/go.mod" ]; then
    echo "cd $qwt && go vet ./..."
  else
    echo ""
  fi
}

# Record a gate result for a ticket.
record_gate() {
  local ticket_id="$1" gate="$2" status="$3" detail="$4"
  local gates_rel="departments/$DEPT/components/$ticket_id/gates.json"
  if ! hs read "$gates_rel" >/dev/null 2>&1; then
    # First touch: create the per-ticket gate record (validated write).
    hs write "$gates_rel" --json "$(jq -n --arg tid "$ticket_id" '{ticket_id: $tid, gates: {}}')" >/dev/null || return 1
  fi
  # State layer: per-file flock + atomic replace (the old fixed-name tmp
  # let two concurrent writers steal each other's file).
  hs jq "$gates_rel" \
    --arg gate "$gate" --arg status "$status" --arg detail "$detail" --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '.gates[$gate] = {status: $status, detail: $detail, checked_at: $ts}' >/dev/null || return 1
}

# Bounce a ticket back to in-progress with a comment explaining why.
# This is called synchronously from sprint-lifecycle.sh, so the ticket is
# already in in-review (meaning it has work on its branch).
bounce_ticket() {
  local ticket_id="$1" reason="$2"
  log "  BOUNCE $ticket_id: $reason"
  # One comment per bounce: the move comment IS the rejection comment.
  # (A separate pre-move ticket-comment.sh used to write a second
  # near-identical comment on every gate bounce.)
  HIVE_SCRIPTED_MOVE=1 HIVE_ROLE=Verification-IC \
    bash "$SCRIPT_DIR/ticket-move.sh" "$DEPT" "$ticket_id" in-progress \
      "Gate failure: $reason" "verification-gates" 2>/dev/null || true
}

# Mark a ticket as gates-passed (does NOT move it to done - IC still reviews)
mark_gates_passed() {
  local ticket_id="$1"
  log "  PASS $ticket_id: all gates passed - awaiting IC review"
  bash "$SCRIPT_DIR/ticket-comment.sh" "$DEPT" "$ticket_id" "verification-gates" \
    "All deterministic gates passed. Awaiting verification IC for logic/design review." 2>/dev/null || true
  hs jq "departments/$DEPT/tickets/in-review/$ticket_id.json" \
    --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '.gates_passed_at = $ts | .gates_passed = true' >/dev/null || return 1
}

# ── Find the ticket file ────────────────────────────────────────────
# The caller (sprint-lifecycle.sh) moves the ticket to in-review before
# calling this script and names it explicitly (--ticket). The 90s daemon
# calls without a name and gets the first ticket in the dept's in-review
# dir. A named ticket that is not in in-review is an error (exit 2 — the
# caller's move raced or failed); an unnamed run with nothing in
# in-review is the normal idle state (exit 0, not an error).
if [ -n "$GATE_TICKET" ]; then
  TICKET_FILE="$TICKET_DIR/in-review/$GATE_TICKET.json"
  [ -f "$TICKET_FILE" ] || TICKET_FILE=""
else
  TICKET_FILE=$(find "$TICKET_DIR/in-review" -name '*.json' -type f 2>/dev/null | sort | head -1)
fi
if [ -z "$TICKET_FILE" ] || [ ! -f "$TICKET_FILE" ]; then
  if [ -n "$GATE_TICKET" ]; then
    log "ticket $GATE_TICKET not found in in-review for dept=$DEPT"
    exit 2
  fi
  log "no ticket in in-review for dept=$DEPT — nothing to gate"
  exit 0
fi

TID=$(jq -r '.id // empty' "$TICKET_FILE")
[ -z "$TID" ] && { log "no ticket id in file"; exit 2; }

# ── Per-ticket gate lock ────────────────────────────────────────────
# The 90s gate daemon (company-start.sh) and the lifecycle's synchronous
# run can target the same in-review ticket. Concurrent runs corrupt each
# other two ways: a shared fixed-name .tmp (one run's mv steals the
# other's, the loser crashes with a rc the lifecycle reads as a spurious
# gate failure), and concurrent pytest in the same worktree (assertion-
# rewrite cache collisions surface as collection errors → a spurious
# 'tests failed' bounce). Serialize per ticket: the lifecycle passes
# --wait (it must get a real evaluation, bounded by a 15-minute lock
# timeout); the daemon skips a busy ticket and retries on its next cycle.
GATE_LOCK_DIR="$COMPANY_DIR/gate-runs"
mkdir -p "$GATE_LOCK_DIR"
GATE_LOCK="$GATE_LOCK_DIR/$DEPT-$TID.lock"
exec 8>"$GATE_LOCK"
if [ "$GATE_WAIT" = "1" ]; then
  if ! flock -w 900 8; then
    log "gate lock for $TID not released within 900s — failing this run"
    exit 2
  fi
else
  if ! flock -n 8; then
    log "another gate run is in progress for $TID — skipping (retry next cycle)"
    exit 0
  fi
fi

# Already gates_passed and the caller did not force a re-run: nothing to
# do. Without this, the 90s daemon re-ran the full test suite AND appended
# a fresh 'All deterministic gates passed' comment on an already-passed
# ticket every single cycle. (The lifecycle resets gates_passed=false
# before its synchronous run, so it always gets a fresh evaluation.)
ALREADY_PASSED=$(jq -r '.gates_passed // false' "$TICKET_FILE" 2>/dev/null)
if [ "$ALREADY_PASSED" = "true" ]; then
  log "  $TID already gates_passed — skipping re-run"
  exit 0
fi

WORKTREE="$PROJECT_ROOT/.worktrees/$TID"
BRANCH="feature/$TID"
GATE_FAIL=""

# ── Deliverable gates (0.23 W3) ───────────────────────────────────────────
# The deterministic quality gate for work_kind=deliverable tickets —
# the deliverable is NAMED, EXISTS, is COMPLETE, and its follow-ups are
# SCOPED. No worktree is created for these tickets, so there are no code
# gates to run; the blind name-match waivers (admin-dept-ticket /
# non-code-ticket) are gone — nothing passes on a name anymore, and a
# deliverable that did not name what it wrote bounces (the deliverable
# path has no legitimate "nothing to check" state).
#
# The input is the doer's summary comment (the format ic-admin.md
# prescribes — the prompt is the contract, this is the enforcement):
#   Delivered: <one paragraph>. Files written:
#   - .company/<path-1>
#   - .company/<path-2>
#   Follow-up tickets filed: <ticket ids, or none>
#
# Sets GATE_FAIL on failure (the caller bounces, the same machinery as
# the code path). Records the four gate results in the per-ticket gate
# record (same shape as the code gates).
run_deliverable_gates() {
  local ticket_id="$1"
  local summary paths followup p target
  GATE_FAIL=""

  # ── Gate D1: deliverable-named ──────────────────────────────────
  # The last ticket comment carrying the 'Files written:' marker names
  # at least one path. No such comment at all is a FAIL of this gate,
  # not a skip.
  summary=$(jq -r '
    [ .comments[]?
      | select((.body // "") | type == "string")
      | select(.body | contains("Files written:"))
    ] | last | .body // empty' "$TICKET_FILE" 2>/dev/null)
  if [ -z "$summary" ]; then
    record_gate "$ticket_id" "deliverable-named" "fail" \
      "no 'Files written:' summary comment on the ticket"
    GATE_FAIL="the doer never posted the deliverable summary comment ('Delivered: … Files written: …')"
    return 0
  fi
  paths=$(printf '%s\n' "$summary" \
    | awk '/Files written:/{f=1; next} /Follow-up tickets filed:/{f=0} f' \
    | sed -e 's/^[[:space:]]*[-*][[:space:]]*//' -e 's/[[:space:]]*$//' \
    | sed '/^$/d')
  if [ -z "$paths" ]; then
    record_gate "$ticket_id" "deliverable-named" "fail" \
      "the summary comment names no paths under 'Files written:'"
    GATE_FAIL="the deliverable is not named (no paths under 'Files written:')"
    return 0
  fi
  record_gate "$ticket_id" "deliverable-named" "pass" \
    "$(printf '%s\n' "$paths" | wc -l | tr -d ' ') path(s) named"

  # ── Gate D2: deliverable-exists ─────────────────────────────────
  # Every named path exists (relative to PROJECT_ROOT or absolute) and
  # is non-empty.
  local missing=""
  while IFS= read -r p; do
    [ -z "$p" ] && continue
    if [ -d "$p" ]; then target="$p"; else target="$PROJECT_ROOT/$p"; fi
    if [ ! -e "$target" ]; then
      missing="$missing $p (missing)"
    elif [ ! -s "$target" ]; then
      missing="$missing $p (empty)"
    fi
  done <<< "$paths"
  if [ -n "$missing" ]; then
    record_gate "$ticket_id" "deliverable-exists" "fail" "missing/empty:${missing}"
    GATE_FAIL="deliverable path(s) missing or empty:${missing}"
    return 0
  fi
  record_gate "$ticket_id" "deliverable-exists" "pass" \
    "every named path exists and is non-empty"

  # ── Gate D3: no-placeholders ───────────────────────────────
  # No named deliverable contains an incomplete marker (the
  # configurable, case-insensitive list) or an empty section heading (a
  # '#' line whose next non-blank line is another heading or EOF).
  # The deterministic half of what verification-ic-admin rejects on.
  local ph_fail="" line_no
  while IFS= read -r p; do
    [ -z "$p" ] && continue
    if [ -d "$p" ]; then target="$p"; else target="$PROJECT_ROOT/$p"; fi
    if grep -qiE "$GATE_DELIVERABLE_MARKERS" "$target" 2>/dev/null; then
      ph_fail="${ph_fail}${p}: incomplete marker at line $(grep -inE "$GATE_DELIVERABLE_MARKERS" "$target" 2>/dev/null | head -1 | cut -d: -f1);"
    fi
    # A heading is EMPTY when the next non-blank line is a heading of
    # the same or shallower level (or EOF). A title whose next line is a
    # deeper sub-heading has a body (the section) and passes.
    line_no=$(awk '
      { lines[NR] = $0 }
      END {
        for (i = 1; i <= NR; i++)
          if (match(lines[i], /^#{1,6}[ \t]+/)) {
            lvl = RLENGTH
            j = i + 1
            while (j <= NR && lines[j] ~ /^[ \t]*$/) j++
            if (j > NR) { print i; exit }
            if (match(lines[j], /^#{1,6}[ \t]+/) && RLENGTH <= lvl)
              { print i; exit }
          }
      }' "$target" 2>/dev/null)
    if [ -n "$line_no" ]; then
      ph_fail="${ph_fail}${p}: empty section heading at line ${line_no};"
    fi
  done <<< "$paths"
  if [ -n "$ph_fail" ]; then
    record_gate "$ticket_id" "no-placeholders" "fail" "$ph_fail"
    GATE_FAIL="incomplete deliverable:${ph_fail}"
    return 0
  fi
  record_gate "$ticket_id" "no-placeholders" "pass" \
    "no incomplete markers or empty sections in any named deliverable"

  # ── Gate D4: followup-scoped ───────────────────────────────
  # Every ticket id on the 'Follow-up tickets filed:' line exists in the
  # company's ticket dirs (any status); a line reading 'none' (or an
  # absent line) passes.
  followup=$(printf '%s\n' "$summary" \
    | grep 'Follow-up tickets filed:' 2>/dev/null | head -1 \
    | sed 's/.*Follow-up tickets filed:[[:space:]]*//')
  if [ -z "$followup" ] || [ "$(printf '%s' "$followup" | tr '[:upper:]' '[:lower:]')" = "none" ]; then
    record_gate "$ticket_id" "followup-scoped" "pass" "no follow-up tickets claimed"
    return 0
  fi
  local bad="" id found
  for id in $(printf '%s' "$followup" | tr ',;' '  ' | tr -s ' '); do
    found=$(find "$COMPANY_DIR/departments" -type f -path "*/tickets/*/${id}.json" 2>/dev/null | head -1)
    [ -z "$found" ] && bad="$bad $id"
  done
  if [ -n "$bad" ]; then
    record_gate "$ticket_id" "followup-scoped" "fail" "unknown ticket id(s):${bad}"
    GATE_FAIL="follow-up ticket id(s) do not exist:${bad}"
  else
    record_gate "$ticket_id" "followup-scoped" "pass" \
      "every named follow-up ticket exists"
  fi
  return 0
}

# ── Pre-gate: classify by WORK KIND (0.23) ──────────────────────────────
# The resolver (dept-helpers.sh work_kind_of) is the single lookup:
# the ticket's work_kind field → the org chart's dept kind → the legacy
# name list. A deliverable-kind ticket runs the deliverable gates
# whether or not a stray worktree exists — a worktree is not a claim on
# the code pipeline. A code-kind ticket runs the strict gates below
# exactly as before; the blind name-match waiver is gone (a code ticket
# with no worktree and no branch now fails Gate 1 — as it should: there
# is no work to verify).
# shellcheck source=/dev/null
. "$SCRIPT_DIR/dept-helpers.sh"
WORK_KIND=$(work_kind_of "$DEPT" "$TICKET_FILE")

if [ "$WORK_KIND" = "deliverable" ]; then
  if [ "$GATE_REQUIRE_DELIVERABLE" != "true" ]; then
    record_gate "$TID" "deliverable-gates" "skip" \
      "require_deliverable_gates=false — deliverable gates disabled for this company"
    mark_gates_passed "$TID"
    exit 0
  fi
  run_deliverable_gates "$TID"
  if [ -n "$GATE_FAIL" ]; then
    bounce_ticket "$TID" "$GATE_FAIL"
    exit 2
  fi
  mark_gates_passed "$TID"
  exit 0
fi

# Code-kind ticket: the strict gates below evaluate its actual work.
# NOTE: skip_tdd_red=true is deliberately NOT a gate. The flag means
# "skip the tester; the engineer works the ticket directly" (set by
# ticket-bounce.sh --skip-tdd-red, the PR-merge-conflict rollback, and
# the 3-strike tester fallback). ticket-move clears it when the ticket
# reaches done, so re-promoted tickets start a fresh TDD cycle. Bouncing
# every flagged ticket here made them permanent zombies:
# engineer re-spawns, ticket bounces, repeat, until the loop safety
# valve defers it, for every sprint, forever. The ticket is in in-review
# because the engineer just exited 0, so the real gates below evaluate
# its actual work; a branch with no test commit fails Gate 3a (TDD
# order) for the right reason.

# ── Gate 1: Worktree exists ─────────────────────────────────────────
if [ ! -d "$WORKTREE" ]; then
  record_gate "$TID" "worktree-exists" "fail" "no worktree at $WORKTREE"
  GATE_FAIL="no worktree found"
else
  record_gate "$TID" "worktree-exists" "pass" "$WORKTREE"
fi

# ── Gate 2: Branch has commits beyond main ──────────────────────────
if [ -z "$GATE_FAIL" ] && [ "$GATE_REQUIRE_COMMITS" = "true" ]; then
  COMMIT_COUNT=$(git -C "$PROJECT_ROOT" rev-list --count "main..$BRANCH" 2>/dev/null || echo "0")
  if [ "$COMMIT_COUNT" -eq 0 ]; then
    record_gate "$TID" "has-commits" "fail" "0 commits beyond main"
    GATE_FAIL="branch has no commits beyond main"
  else
    record_gate "$TID" "has-commits" "pass" "$COMMIT_COUNT commits"
  fi
fi

# ── Gate 3a: TDD order ─────────────────────────────────────────────
# The first commit on this branch THAT MENTIONS THIS TICKET must touch a
# test file. Filtering by ticket id prevents misfires from foreign commits
# on branch ancestry.
if [ -z "$GATE_FAIL" ] && [ "$GATE_REQUIRE_TESTS" = "true" ]; then
  BASE=$(git -C "$PROJECT_ROOT" merge-base main "$BRANCH" 2>/dev/null || echo "")
  if [ -n "$BASE" ]; then
    FIRST_COMMIT=$(git -C "$PROJECT_ROOT" log --reverse --format='%H %s' "$BASE..$BRANCH" 2>/dev/null \
      | grep -F "$TID" | head -1 | awk '{print $1}')
    if [ -z "$FIRST_COMMIT" ]; then
      record_gate "$TID" "tdd-order" "fail" "no commit on branch mentions $TID"
      GATE_FAIL="TDD violation: no commit on the feature branch mentions ticket $TID in its message."
    else
      FIRST_FILES=$(git -C "$PROJECT_ROOT" diff-tree --no-commit-id --name-only -r "$FIRST_COMMIT" 2>/dev/null)
      if echo "$FIRST_FILES" | grep -qE '(^|/)(tests?|__tests__|spec)(/|$)' \
         || echo "$FIRST_FILES" | grep -qE '(test_|_test\.|\.test\.|\.spec\.)'; then
        record_gate "$TID" "tdd-order" "pass" "first $TID commit ($FIRST_COMMIT) touches a test file"
      else
        record_gate "$TID" "tdd-order" "fail" "first $TID commit ($FIRST_COMMIT) does not touch a test file"
        GATE_FAIL="TDD violation: the first commit for $TID must add/modify a test file."
      fi
    fi
  fi
fi

# ── Gate 3b: Tests EXIST for changed code ───────────────────────────
if [ -z "$GATE_FAIL" ] && [ "$GATE_REQUIRE_TESTS" = "true" ]; then
  CHANGED=$(git -C "$PROJECT_ROOT" diff --name-only "main..$BRANCH" 2>/dev/null | \
    grep -vE '(test|spec|__tests__)' | \
    grep -E '\.(js|ts|jsx|tsx|py|rs|go|java|c|cpp|h)$' || true)
  TEST_FILES=$(git -C "$PROJECT_ROOT" diff --name-only "main..$BRANCH" 2>/dev/null | \
    grep -E '(test|spec|__tests__)' || true)
  if [ -n "$CHANGED" ] && [ -z "$TEST_FILES" ]; then
    record_gate "$TID" "tests-exist" "fail" "code changed but no test files added/modified"
    GATE_FAIL="no tests for changed code"
  else
    record_gate "$TID" "tests-exist" "pass" "$(echo "$TEST_FILES" | wc -l) test files touched"
  fi
fi

# ── Gate 4: All tests pass ──────────────────────────────────────────
if [ -z "$GATE_FAIL" ]; then
  TEST_CMD=$(detect_test_cmd "$WORKTREE")
  if [ -z "$TEST_CMD" ]; then
    record_gate "$TID" "tests-pass" "skip" "no test framework detected"
  else
    if TEST_OUT=$(bash -c "$TEST_CMD" 2>&1); then
      record_gate "$TID" "tests-pass" "pass" "exit 0"
    else
      FAIL_FILE="$COMPANY_DIR/departments/$DEPT/components/$TID/test-output.log"
      mkdir -p "$(dirname "$FAIL_FILE")"
      # T3 (0.15): tmp + rename — a single commit point. The gate result
      # names this file for the VP and the dashboard reads it; a truncate
      # of a multi-KB test output is a wide empty/partial window.
      echo "$TEST_OUT" > "$FAIL_FILE.tmp.$$"
      mv -f "$FAIL_FILE.tmp.$$" "$FAIL_FILE"
      record_gate "$TID" "tests-pass" "fail" "see $FAIL_FILE"
      GATE_FAIL="tests failed (output saved to $FAIL_FILE)"
    fi
  fi
fi

# ── Gate 5: Linter passes ───────────────────────────────────────────
if [ -z "$GATE_FAIL" ] && [ "$GATE_REQUIRE_LINT" = "true" ]; then
  LINT_CMD=$(detect_lint_cmd "$WORKTREE")
  if [ -z "$LINT_CMD" ]; then
    record_gate "$TID" "lint-pass" "skip" "no linter detected"
  else
    if LINT_OUT=$(bash -c "$LINT_CMD" 2>&1); then
      record_gate "$TID" "lint-pass" "pass" "clean"
    else
      record_gate "$TID" "lint-pass" "fail" "$(echo "$LINT_OUT" | head -3)"
      GATE_FAIL="linter failed"
    fi
  fi
fi

# ── Gate 6: Security audit ──────────────────────────────────────────
if [ -z "$GATE_FAIL" ] && [ "$GATE_REQUIRE_SECURITY" = "true" ]; then
  SEC_CMD=$(bash "$SCRIPT_DIR/security-audit.sh" cmd "$WORKTREE" 2>/dev/null)
  if [ -z "$SEC_CMD" ]; then
    # No security tool installed for this stack (e.g. Python without
    # bandit/pip-audit). Skip, like the tests-pass and lint-pass gates do
    # when no framework/linter is detected — hard-failing here bounced
    # EVERY code ticket on any project without the audit tool installed.
    # The detail names the stack and what to install, and says NOT
    # scanned: on the dashboard a skip must never read like a pass.
    SEC_HINT=$(bash "$SCRIPT_DIR/security-audit.sh" hint "$WORKTREE" 2>/dev/null)
    SEC_DETAIL="SKIPPED - no security tool available for this stack; NOT scanned (install: ${SEC_HINT:-unknown stack})"
    record_gate "$TID" "security-clean" "skip" "$SEC_DETAIL"
    # Log the skip too: the gate output is what operators read, and a
    # silent skip reads exactly like a pass.
    log "  SKIP security-clean: $SEC_DETAIL"
  else
    # set -e safe: the || captures the audit's exit code without tripping
    # the shell's errexit (the original `if SEC_OUT=$(...)` shape).
    SEC_RC=0
    SEC_OUT=$(bash -c "$SEC_CMD" 2>&1) || SEC_RC=$?
    # The exit code alone is not trustworthy: the field box's bandit build
    # (py3.16, 2026-12-17) exits 0 despite reporting "High: 4". Count
    # fail-worthy findings from the report as well — via security-audit.sh's
    # `hits` parser, which scopes the count to the SEVERITY block and to
    # High/Undefined only. The naive whole-report grep this replaces also
    # matched the "by confidence" block (same Undefined/Medium/High
    # labels): bandit 1.9.4 counts low-severity/high-confidence noise there
    # even on a zero-issue tree, and the field box bounced CLEAN marketing
    # trees on a phantom "High: 24" — no code ticket could complete
    # (2026-12-18). Stacks that emit no severity summary get SEC_HITS=0 —
    # rc rules, behavior unchanged.
    SEC_HITS=$(printf '%s\n' "$SEC_OUT" | bash "$SCRIPT_DIR/security-audit.sh" hits)
    if [ "$SEC_RC" = "0" ] && [ "$SEC_HITS" = "0" ]; then
      record_gate "$TID" "security-clean" "pass" "no high-severity vulnerabilities"
      log "  PASS security-clean: clean"
    else
      # Actionable detail first: bandit's finding lines (">> Issue: ..."),
      # so a bounced agent sees WHAT to fix. Then anything non-INFO (a
      # traceback, a tool error). The old head -3 of raw output showed only
      # bandit's "Run started:"/"Test results:" headers whenever the report
      # had no findings to print — the same un-actionable-bounce disease as
      # the INFO noise (IT-0001 bounced ~20x on "profile include tests:
      # None"; MARKETING-0009 bounced on three header lines, 2026-12-18).
      # The blank-output fallback below still covers everything else.
      SEC_FAIL_DETAIL=$(printf '%s\n' "$SEC_OUT" | grep -E '^>> Issue' | head -3)
      [ -n "$SEC_FAIL_DETAIL" ] || SEC_FAIL_DETAIL=$(printf '%s\n' "$SEC_OUT" | grep -vE '^\[main\][[:space:]]+INFO' | head -3)
      # A FAIL detail is never blank: an audit that exits non-zero with no
      # output (crash, missing binary, wiped stderr) must still tell the
      # operator why the ticket bounced.
      [ -n "$SEC_FAIL_DETAIL" ] || SEC_FAIL_DETAIL="audit command exited $SEC_RC with no output — verify the tool is installed and runnable (hint: $(bash "$SCRIPT_DIR/security-audit.sh" hint "$WORKTREE" 2>/dev/null))"
      record_gate "$TID" "security-clean" "fail" "$SEC_FAIL_DETAIL"
      log "  FAIL security-clean: $SEC_FAIL_DETAIL"
      GATE_FAIL="security audit failed"
    fi
  fi
fi

# ── Final: bounce or mark passed ────────────────────────────────────
if [ -n "$GATE_FAIL" ]; then
  bounce_ticket "$TID" "$GATE_FAIL"
  exit 2
else
  mark_gates_passed "$TID"
  exit 0
fi
