#!/usr/bin/env bash
cd "$HOME/hive-test" || exit 1
for i in $(seq 1 360); do
  sleep 60
  S=$(python3 -c 'import json;d=json.load(open(".company/sprints/current.json"));print(d["stage"],d["loop_iteration"])' 2>/dev/null)
  IP=$(find .company/departments/*/tickets/in-progress -name "*.json" 2>/dev/null | wc -l)
  IR=$(find .company/departments/*/tickets/in-review -name "*.json" 2>/dev/null | wc -l)
  D=$(find .company/departments/*/tickets/done -name "*.json" 2>/dev/null | wc -l)
  M=$(tail -1 .company/logs/worktree-merger.log 2>/dev/null)
  echo "$(date +%H:%M) stage=$S ip=$IP ir=$IR done=$D ${M:+MERGER: $M}" >> "$HOME/hive-test/assistant-digest.log"
done
