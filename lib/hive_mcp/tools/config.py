"""Config tools — the live settings adjuster (0.24).

The dashboard's Config tab reads the merged config (secrets masked)
and writes single keys through these tools. Both are thin bridges to
the CLI's canonical config commands: `hive config show --json` (the one
masked machine face) and `hive config set` (type-checked TOML value,
text-preserving upsert, parse-verified before the file is touched).
No TOML logic here, none in the dashboard.
"""

from __future__ import annotations

from hive_mcp.shell import run


def register(server: Server) -> None:
    @server.tool()
    def config_get() -> dict:
        """The merged config document (install defaults + user config),
        secrets masked. The dashboard Config tab's live-settings source
        of truth."""
        return run("config-show-json").to_dict()

    @server.tool()
    def config_set(section: str, key: str, value: str) -> dict:
        """Set one config key (e.g. section='llm', key='model'). The
        value is rendered as type-checked TOML, the upsert is verified
        by re-parsing before the file is written. Changes apply to
        agents spawned after the write."""
        return run("config-set", section, key, value).to_dict()
