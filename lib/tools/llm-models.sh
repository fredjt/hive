#!/bin/bash
# llm-models.sh  (Config tab "Load models", 0.25)
#
# Machine face of `hive llm models --json`: lists the model IDs the
# configured endpoint advertises. The dashboard's Config tab POSTs
# /api/config/models, which spawns THIS script directly — no MCP hop,
# so shipping it never restarts a possibly-busy MCP server mid-sprint.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HS_LIB_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
HS_PYTHON="${HIVE_CONFIG_PYTHON:-}"
if [ -z "$HS_PYTHON" ] && [ -x "$HS_LIB_DIR/venv/bin/python" ]; then
  HS_PYTHON="$HS_LIB_DIR/venv/bin/python"
fi
[ -z "$HS_PYTHON" ] && HS_PYTHON="$(command -v python3 || command -v python || true)"
[ -n "$HS_PYTHON" ] || { echo "llm-models: no python found" >&2; exit 1; }
PYTHONPATH="$HS_LIB_DIR" "$HS_PYTHON" -m hive_cli.main llm models --json "$@"
