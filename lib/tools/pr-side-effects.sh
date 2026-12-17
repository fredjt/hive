#!/usr/bin/env bash
# pr-side-effects.sh — the gh-PR process edge for ticket moves.
#
# G1/G2 split: the ticket STATE mutation (file move, role/gate policy,
# done/in-progress field updates) lives in the state layer
# (lib/hive_state) and returns a pr_action decision. The PROCESS side
# effects — opening/merging/closing the PR via gh — live here, shared by
# ticket-move.sh and ticket-approve.sh so both paths behave identically.
#
#   source "$(dirname "$0")/pr-side-effects.sh"
#   hive_pr_side_effects <pr_action> <dept> <ticket-id> <reason> <comment> <author> <project-root>
#
# pr_action: none | open | merge | close
# Exit: 0 (side effects are best-effort; the move itself already committed).

hive_pr_side_effects() {
  local PR_ACTION="$1" DEPT="$2" TICKET_ID="$3" REASON="${4:-}" COMMENT="${5:-}" AUTHOR="${6:-ticket-move}" PROJ_ROOT="$7"
  local SCRIPT_DIR; SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local PR_LOG_DIR="${COMPANY_DIR:?hive_pr_side_effects: COMPANY_DIR not set}/logs"
  mkdir -p "$PR_LOG_DIR"
  [ -n "$PROJ_ROOT" ] || PROJ_ROOT="$(cd "$COMPANY_DIR/.." 2>/dev/null && pwd)"

  case "$PR_ACTION" in
    none|"")
      return 0
      ;;
    open)
      local PR_OPEN_OUT PR_NUM
      PR_OPEN_OUT=""
      if [ -x "$SCRIPT_DIR/gh-pr-open.sh" ]; then
        PR_OPEN_OUT=$(bash "$SCRIPT_DIR/gh-pr-open.sh" "feature/$TICKET_ID" "$TICKET_ID" "$PROJ_ROOT" 2>&1 \
          | tee -a "$PR_LOG_DIR/gh-pr-open.log") || true
      fi
      PR_NUM=$(echo "$PR_OPEN_OUT" | grep -oE 'pr_num=[0-9]+|opened PR #[0-9]+|already open for [^ ]+' \
                | grep -oE '[0-9]+' | tail -1)
      if [ -n "$PR_NUM" ]; then
        echo "PR opened: #$PR_NUM"
      else
        # Field run 2026-12-17 (hive-test): the reason (e.g. "no-opt-in:
        # pushes/PRs disabled for this company") used to die in
        # logs/gh-pr-open.log while the pipeline logged a bare "no number"
        # and marched on to done + branch deletion. Surface the first
        # non-blank output line here so the main log shows WHY.
        _pr_reason=$(printf '%s\n' "$PR_OPEN_OUT" | grep -vE '^[[:space:]]*$' | head -1)
        echo "PR ready for review (no number)${_pr_reason:+ — $_pr_reason}"
      fi
      ;;
    close)
      if [ -x "$SCRIPT_DIR/gh-pr-close.sh" ]; then
        HIVE_PR_OP_AUTHORIZED=1 bash "$SCRIPT_DIR/gh-pr-close.sh" \
          "feature/$TICKET_ID" "$TICKET_ID" "$PROJ_ROOT" --reason "${COMMENT:-Ticket rejected.}" \
          >> "$PR_LOG_DIR/gh-pr-close.log" 2>&1 || true
      fi
      ;;
    merge)
      # No-remote projects merge locally. The gh API path is meaningless
      # without an origin, and field run 2026-12-14 (hive-test) showed the
      # consequence: tickets reached done with their code still unmerged on
      # feature/<TID> (main sat at the initial commit) while every later
      # ticket branched from the empty tree. With no origin configured,
      # merge the branch into PROJ_ROOT's checked-out branch (main) with
      # --no-ff; a conflict rolls back through the same state-layer path
      # the gh conflict uses.
      # Local merge whenever the gh path cannot deliver: no origin at
      # all, OR a github origin with push/PR opt-in OFF. Field run
      # 2026-12-17 (hive-test): gh-pr-open/merge exited at the no-opt-in
      # gate, tickets still moved to done, and their branches were
      # orphaned (main never received the work; the merger then deleted
      # the local branches). Same --no-ff merge, same conflict rollback.
      if ! git -C "$PROJ_ROOT" remote get-url origin >/dev/null 2>&1 \
         || [ ! -f "${COMPANY_DIR:-$PROJ_ROOT/.company}/push-enabled" ]; then
        if ! git -C "$PROJ_ROOT" rev-parse --verify "feature/$TICKET_ID" >/dev/null 2>&1; then
          echo "[$(date -u +%FT%TZ)] $TICKET_ID: no branch feature/$TICKET_ID; local merge skipped (no remote)" \
            >> "$PR_LOG_DIR/local-merge.log" 2>&1
          return 0
        fi
        local LMERGE_RC=0 LMERGE_OUT
        LMERGE_OUT=$(git -C "$PROJ_ROOT" merge --no-ff "feature/$TICKET_ID" \
          -m "Merge feature/$TICKET_ID ($TICKET_ID)" 2>&1) || LMERGE_RC=$?
        echo "[$(date -u +%FT%TZ)] $TICKET_ID local merge rc=$LMERGE_RC: $(printf '%s' "$LMERGE_OUT" | tr '\n' ' ' | head -c 500)" \
          >> "$PR_LOG_DIR/local-merge.log"
        if [ "$LMERGE_RC" = "0" ]; then
          bash "$SCRIPT_DIR/ticket-comment.sh" "$DEPT" "$TICKET_ID" "ticket-move" \
            "✅ Local merge on done — feature/${TICKET_ID} → main (PR path unavailable: no remote or push opt-in off)." \
            2>/dev/null || true
        elif printf '%s' "$LMERGE_OUT" | grep -q 'CONFLICT'; then
          echo "[ticket-move] local merge conflict for $TICKET_ID; rolling back to in-progress." >&2
          hs ticket-rollback-conflict --dept "$DEPT" --ticket "$TICKET_ID" >/dev/null || true
          echo "Rolled back $TICKET_ID: done -> in-progress (local merge conflict)"
        else
          echo "[ticket-move] local merge failed for $TICKET_ID rc=$LMERGE_RC" >&2
          bash "$SCRIPT_DIR/ticket-comment.sh" "$DEPT" "$TICKET_ID" "ticket-move" \
            "⚠️ Local merge FAILED on done (no remote configured; rc=$LMERGE_RC): $(printf '%s' "$LMERGE_OUT" | head -3 | tr '\n' ' ')" \
            2>/dev/null || true
        fi
        return 0
      fi
      if [ ! -x "$SCRIPT_DIR/gh-pr-merge.sh" ]; then
        return 0
      fi
      HIVE_PR_OP_AUTHORIZED=1 bash "$SCRIPT_DIR/gh-pr-merge.sh" \
        "feature/$TICKET_ID" "$PROJ_ROOT" \
        >> "$PR_LOG_DIR/gh-pr-merge.log" 2>&1
      local MERGE_RC=$?
      if [ "$MERGE_RC" = "0" ]; then
        bash "$SCRIPT_DIR/ticket-comment.sh" "$DEPT" "$TICKET_ID" "ticket-move" \
          "✅ PR merged on done — feature/${TICKET_ID} → main." 2>/dev/null || true
      elif [ "$MERGE_RC" = "5" ]; then
        # PR merge conflict: roll the ticket back through the state layer
        # (done -> in-progress, skip_tdd_red=true, verification cleared).
        echo "[ticket-move] PR merge conflict for $TICKET_ID; rolling back to in-progress with skip_tdd_red=true." >&2
        hs ticket-rollback-conflict --dept "$DEPT" --ticket "$TICKET_ID" >/dev/null || true
        echo "Rolled back $TICKET_ID: done -> in-progress (PR conflict)"
      else
        echo "[ticket-move] gh-pr-merge.sh exited $MERGE_RC for $TICKET_ID (see $PR_LOG_DIR/gh-pr-merge.log)" >&2
        local TAIL
        TAIL=$(tail -20 "$PR_LOG_DIR/gh-pr-merge.log" 2>/dev/null | tr '\n' ' ' | head -c 800)
        bash "$SCRIPT_DIR/ticket-comment.sh" "$DEPT" "$TICKET_ID" "ticket-move" \
          "⚠️ PR merge FAILED on done (gh-pr-merge.sh exit=$MERGE_RC) — ticket left in done; PR may still be open. Tail of merge log: ${TAIL}" \
          2>/dev/null || true
      fi
      ;;
  esac
  return 0
}
