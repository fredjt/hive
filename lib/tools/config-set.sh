#!/bin/bash
# config-set.sh <section> <key> <value>  (live settings adjuster, 0.24)
#
# The canonical write path — the CLI's `config set`: type-checked TOML
# value rendering, text-preserving upsert, parse-verified BEFORE the
# file is touched. The dashboard's Config tab saves through the
# config_set MCP tool. Changes apply to agents spawned after the write
# (the harness resolves config per spawn).
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HS_LIB_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
HS_PYTHON="${HIVE_CONFIG_PYTHON:-}"
if [ -z "$HS_PYTHON" ] && [ -x "$HS_LIB_DIR/venv/bin/python" ]; then
  HS_PYTHON="$HS_LIB_DIR/venv/bin/python"
fi
[ -z "$HS_PYTHON" ] && HS_PYTHON="$(command -v python3 || command -v python || true)"
[ -n "$HS_PYTHON" ] || { echo "config-set: no python found" >&2; exit 1; }
[ $# -eq 3 ] || { echo "config-set: usage: config-set.sh <section> <key> <value>" >&2; exit 2; }
PYTHONPATH="$HS_LIB_DIR" "$HS_PYTHON" -m hive_cli.main config set "$1.$2" "$3"
