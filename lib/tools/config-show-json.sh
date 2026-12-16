#!/bin/bash
# config-show-json.sh  (live settings adjuster, 0.24)
#
# The machine face of the merged config: install defaults + user config,
# secrets masked — the same document `hive config show --json` prints.
# The dashboard's Config tab reads it through the config_get MCP tool.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HS_LIB_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
HS_PYTHON="${HIVE_CONFIG_PYTHON:-}"
if [ -z "$HS_PYTHON" ] && [ -x "$HS_LIB_DIR/venv/bin/python" ]; then
  HS_PYTHON="$HS_LIB_DIR/venv/bin/python"
fi
[ -z "$HS_PYTHON" ] && HS_PYTHON="$(command -v python3 || command -v python || true)"
[ -n "$HS_PYTHON" ] || { echo "config-show-json: no python found" >&2; exit 1; }
PYTHONPATH="$HS_LIB_DIR" "$HS_PYTHON" -m hive_cli.main config show --json
