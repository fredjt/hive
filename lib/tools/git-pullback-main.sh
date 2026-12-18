#!/usr/bin/env bash
set -uo pipefail

# git-pullback-main.sh — pull origin/main into the project root's main
# checkout after a GitHub-side merge, and TELL THE TRUTH about the result.
#
# Field lesson (2026-12-18, hive-test): gh-pr-merge.sh's pullback was
# three `|| true`s with swallowed output plus an unconditional "local
# main updated" echo. PRs #8/#2 merged on GitHub while local main stayed
# 9 commits behind — untracked working-tree files in the root checkout
# (marketing/*.md, written by earlier agent runs) made every
# `pull --ff-only` abort, the aborts were swallowed, and the Git page
# showed frozen history for hours while the log claimed success.
#
# This script verifies each step and exits non-zero with the real reason.
# Untracked files that block the fast-forward are MOVED ASIDE (backed
# up under /tmp, never deleted) so the ff can land — and the move is
# reported. Callers must surface a failure, never echo success over it.
#
# Usage: git-pullback-main.sh [project-root]
# Exit:  0 = main now contains origin/main (updated, or already true)
#        1 = fetch failed (network/auth)
#        2 = no origin / bad root / root not on main and ref not updatable
#        3 = ff-only pull failed (diverged history, or conflicts that
#            moving untracked aside did not resolve)

ROOT="${1:-${PROJECT_ROOT:-$PWD}}"
ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || { echo "git-pullback: bad project root" >&2; exit 2; }
cd "$ROOT" || exit 2

git remote get-url origin >/dev/null 2>&1 || {
  echo "git-pullback: no origin remote — nothing to pull back" >&2; exit 2; }

FETCH_OUT=$(git fetch origin main 2>&1) || {
  echo "git-pullback: fetch origin main FAILED: $FETCH_OUT" >&2; exit 1; }

BR=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
if [ "$BR" != "main" ]; then
  # main is not the checked-out branch: update the ref without a checkout
  # when possible (fails while main is checked out elsewhere — then the
  # operator must reconcile).
  REF_OUT=$(git fetch origin main:main 2>&1) || {
    echo "git-pullback: root is on '$BR', not main; updating the main ref also failed: $REF_OUT" >&2
    echo "git-pullback: reconcile main manually (checkout main; git pull --ff-only)" >&2
    exit 2; }
  echo "git-pullback: main ref updated to origin/main (root checkout is on $BR)"
  exit 0
fi

MERGE_OUT=$(git merge --ff-only origin/main 2>&1) && {
  echo "git-pullback: main already up to date with origin/main"; exit 0; }

# Untracked working-tree files that origin/main wants to write abort the
# merge. Move them aside (backed up, never deleted) and retry once.
MOVED=$(printf '%s\n' "$MERGE_OUT" | sed -n '/untracked working tree files/,/^$/p' | grep -E '^[[:space:]]' | tr -d '\t ')
if [ -n "$MOVED" ]; then
  BK="/tmp/hive-pullback-backup-$(date +%s)"
  mkdir -p "$BK"
  for p in $MOVED; do
    [ -e "$p" ] || continue
    mkdir -p "$BK/$(dirname "$p")" && mv "$p" "$BK/$p" \
      && echo "git-pullback: moved untracked '$p' aside -> $BK"
  done
  RETRY=$(git merge --ff-only origin/main 2>&1) && {
    echo "git-pullback: main fast-forwarded to origin/main (untracked files backed up under $BK)"
    exit 0; }
  echo "git-pullback: ff-only pull FAILED after moving untracked aside: $RETRY" >&2
  exit 3
fi

echo "git-pullback: ff-only pull FAILED (diverged history, or local changes): $MERGE_OUT" >&2
exit 3
