"""0.24 live settings adjuster — the config bridge scripts, and the
harness's [runtime] config layer (env > config > table precedence).

The write path is the CLI's canonical `config set` (type-checked TOML
value, text-preserving upsert, parse-verified before the file is
touched); the read path is `config show --json` (secrets masked).
Both are exercised through their real bridges (lib/tools scripts),
not by re-implementing the logic here.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "lib" / "tools"


def _run(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(
        ["bash", str(TOOLS / script), *args],
        capture_output=True, text=True, timeout=30, env=e,
    )


class TestConfigBridgeScripts:
    """config-show-json.sh / config-set.sh against a HIVE_CONFIG tmp file."""

    def test_show_json_masks_secrets(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text('[llm]\nmodel = "m1"\napi_key = "sk-secret"\n')
        r = _run("config-show-json.sh", env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        doc = json.loads(r.stdout)
        assert doc["llm"]["model"] == "m1"
        # The secret is masked, never echoed.
        assert doc["llm"]["api_key"] == "<set \u2014 masked>"
        assert "sk-secret" not in r.stdout

    def test_show_json_carries_runtime_section(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text('[runtime]\nthinking = "high"\n')
        r = _run("config-show-json.sh", env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        doc = json.loads(r.stdout)
        assert doc["runtime"]["thinking"] == "high"

    def test_show_json_masks_verification_api_key(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text('[verification]\napi_key = "vk-secret"\n')
        r = _run("config-show-json.sh", env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        # The profile's secret is masked by the same name-based rule.
        assert "vk-secret" not in r.stdout
        doc = json.loads(r.stdout)
        assert doc["verification"]["api_key"] == "<set \u2014 masked>"

    def test_set_verification_section_roundtrip(self, tmp_path):
        cfg = tmp_path / "config.toml"
        r = _run("config-set.sh", "verification", "thinking", "low",
                 env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        assert "Wrote verification.thinking" in r.stdout
        g = _run("config-get.sh", "verification", "thinking",
                 env={"HIVE_CONFIG": str(cfg)})
        assert g.stdout.strip() == "low"

    def test_set_get_roundtrip(self, tmp_path):
        cfg = tmp_path / "config.toml"
        r = _run("config-set.sh", "llm", "model", "new-model",
                 env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        assert "Wrote llm.model" in r.stdout
        g = _run("config-get.sh", "llm", "model", env={"HIVE_CONFIG": str(cfg)})
        assert g.stdout.strip() == "new-model"

    def test_set_requires_three_args(self):
        r = _run("config-set.sh", "llm", "model")
        assert r.returncode == 2

    def test_set_creates_user_config_when_missing(self, tmp_path):
        cfg = tmp_path / "config.toml"  # absent
        r = _run("config-set.sh", "runtime", "thinking", "low",
                 env={"HIVE_CONFIG": str(cfg)})
        assert r.returncode == 0, r.stderr
        assert cfg.is_file()
        assert "runtime" in cfg.read_text()


class TestRuntimeConfigLayer:
    """The harness resolves [runtime] between the HIVE_* env vars and
    the role tables. Each check runs in a FRESH interpreter (the xdist
    contract: subprocess isolation, never an in-process import of a lib
    module the worker already holds)."""

    # The harness file is agent-harness.py (hyphen) — not importable by
    # name, so each fresh interpreter loads it by file path.
    def _hcode(self, body: str) -> str:
        # body is ALREADY formatted by the caller (no % left in it); the
        # % here converts the three path placeholders of the template.
        tmpl = (
            "import importlib.util, sys;"
            "sys.path.insert(0, %r);"
            "sys.path.insert(0, %r);"
            "spec = importlib.util.spec_from_file_location("
            "'agent_harness', %r);"
            "m = importlib.util.module_from_spec(spec);"
            "sys.modules['agent_harness'] = m;"
            "spec.loader.exec_module(m);"
            "ah = m;"
        )
        return (tmpl + body) % (
            str(REPO / "lib" / "core"), str(REPO / "lib"),
            str(REPO / "lib" / "core" / "agent-harness.py"))

    def _resolve(self, tmp_path, cfg_text, agent="ic-engineer",
                 explicit=None):
        cfg = tmp_path / "config.toml"
        cfg.write_text(cfg_text)
        code = self._hcode(
            "print(ah.resolve_thinking(agent=%r, explicit=%r))"
            % (agent, explicit)
        )
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HIVE_CONFIG": str(cfg),
                 "HIVE_AGENT": agent},
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def test_config_beats_table(self, tmp_path):
        # ic-engineer's table entry is "off"; the config says high.
        assert self._resolve(tmp_path, '[runtime]\nthinking = "high"') == "high"

    def test_env_beats_config(self, tmp_path):
        assert self._resolve(
            tmp_path, '[runtime]\nthinking = "high"', explicit="low") == "low"

    def test_unset_uses_table(self, tmp_path):
        # '' = unset → the per-role table applies (ic-engineer → off).
        assert self._resolve(tmp_path, '[runtime]\nthinking = ""') == "off"

    def test_max_turns_fallback(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text('[runtime]\nmax_turns = 80\n')
        code = self._hcode(
            "print(ah._runtime_config('max_turns', 50))")
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HIVE_CONFIG": str(cfg)},
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "80"

    def test_unreadable_config_is_silent(self, tmp_path):
        # A config read that fails for ANY reason must not crash the
        # spawn — _runtime_config returns its default instead. The
        # shipped defaults layer still answers: an unknown key falls
        # to the caller's default, and thinking falls to the shipped
        # "low" (silent fall-through, never a crash).
        code = self._hcode(
            "print(ah._runtime_config('no_such_key', 'off'))\n"
            "print(ah._runtime_config('thinking', 'off'))")
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "HIVE_CONFIG": str(tmp_path / "does-not-exist.toml")},
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.split() == ["off", "low"]

    def test_verification_thinking_beats_runtime(self, tmp_path):
        # The [verification] layer overrides [runtime] for verification
        # agents: runtime says high, verification says low → low.
        cfg = ('[runtime]\nthinking = "high"\n'
               '[verification]\nthinking = "low"')
        assert self._resolve(
            tmp_path, cfg, agent="verification-ic") == "low"

    def test_verification_unset_inherits_runtime(self, tmp_path):
        cfg = ('[runtime]\nthinking = "high"\n'
               '[verification]\nthinking = ""')
        assert self._resolve(
            tmp_path, cfg, agent="verification-ic") == "high"

    def test_verification_layer_does_not_leak(self, tmp_path):
        # A non-verification agent never reads [verification].thinking:
        # ic-admin's table entry (low) wins over the layer's high.
        cfg = '[verification]\nthinking = "high"'
        assert self._resolve(tmp_path, cfg, agent="ic-admin") == "low"
        # verification-ic-admin reads the layer (agent starts with
        # "verification").
        assert self._resolve(
            tmp_path, '[verification]\nthinking = "off"',
            agent="verification-ic-admin") == "off"

    def test_resolve_max_turns_layers(self, tmp_path):
        def _mt(cfg_text, agent, cli=None):
            cfg = tmp_path / "config.toml"
            cfg.write_text(cfg_text)
            code = self._hcode("print(ah._resolve_max_turns(%r))" % cli)
            r = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True, text=True, timeout=30,
                env={**os.environ, "HIVE_CONFIG": str(cfg),
                     "HIVE_AGENT": agent},
            )
            assert r.returncode == 0, r.stderr
            return r.stdout.strip()

        base = '[runtime]\nmax_turns = 80'
        assert _mt(base, "ic-engineer") == "80"
        # The verification layer wins for verification agents only,
        # and only when > 0 (0 = inherit).
        assert _mt(base + '\n[verification]\nmax_turns = 25',
                   "verification-ic") == "25"
        assert _mt(base + '\n[verification]\nmax_turns = 25',
                   "ic-engineer") == "80"
        assert _mt(base + '\n[verification]\nmax_turns = 0',
                   "verification-ic") == "80"
        # The CLI arg (the MAX_TURNS env path) beats everything.
        assert _mt(base + '\n[verification]\nmax_turns = 25',
                   "verification-ic", cli=7) == "7"

    # --- per-role [thinking] layer (the Config tab's per-role dropdowns)

    def test_per_role_beats_runtime(self, tmp_path):
        # The per-role section is the most specific config layer:
        # runtime says high, ic-engineer's own key says low → low.
        cfg = ('[runtime]\nthinking = "high"\n'
               '[thinking]\nic-engineer = "low"')
        assert self._resolve(tmp_path, cfg) == "low"

    def test_per_role_beats_verification_profile(self, tmp_path):
        # Per-role wins over the blanket [verification] knob for the
        # role it names (verification-ic's table entry is high anyway —
        # the profile says off, the per-role key says high).
        cfg = ('[verification]\nthinking = "off"\n'
               '[thinking]\nverification-ic = "high"')
        assert self._resolve(
            tmp_path, cfg, agent="verification-ic") == "high"

    def test_per_role_empty_inherits(self, tmp_path):
        # '' = unset — the chain falls through: with a global layer set,
        # runtime high applies to ic-admin (NOT the table's low).
        cfg = '[runtime]\nthinking = "high"\n[thinking]\nic-admin = ""'
        assert self._resolve(tmp_path, cfg, agent="ic-admin") == "high"
        # With no global layer set, the table wins (ic-admin → low).
        assert self._resolve(
            tmp_path, '[thinking]\nic-admin = ""',
            agent="ic-admin") == "low"

    def test_per_role_invalid_falls_through(self, tmp_path):
        # A value outside VALID_THINKING never crashes the spawn — it
        # falls through to the next layer (runtime high).
        cfg = ('[runtime]\nthinking = "high"\n'
               '[thinking]\nic-admin = "bogus"')
        assert self._resolve(tmp_path, cfg, agent="ic-admin") == "high"

    def test_per_role_does_not_leak_across_roles(self, tmp_path):
        # A role with no [thinking] key never reads ic-admin's — it
        # lands on the shipped [runtime] default ("low"), not "high".
        assert self._resolve(
            tmp_path, '[thinking]\nic-admin = "high"') == "low"

    def test_env_beats_per_role(self, tmp_path):
        cfg = '[thinking]\nic-engineer = "low"'
        assert self._resolve(
            tmp_path, cfg, agent="ic-engineer",
            explicit="high") == "high"

    def test_unseeded_role_key_works(self, tmp_path):
        # The roster is open-ended: a role the defaults file never
        # seeded (vp-legal) is still a valid [thinking] key.
        cfg = ('[runtime]\nthinking = "high"\n'
               '[thinking]\nvp-legal = "off"')
        assert self._resolve(
            tmp_path, cfg, agent="vp-legal") == "off"
