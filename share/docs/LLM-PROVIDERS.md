# LLM Providers

The agent harness (`lib/core/agent-harness.py`) talks to LLM provider APIs
directly. Provider selection is **explicit**: name the provider, and the
harness speaks that provider's native wire format. Base-URL detection
exists only as a fallback for setups that predate the `[llm]` config
section.

## Config surface and precedence

Per value, the precedence is:

```
HIVE_* env vars  >  ~/.config/hive/config.toml [llm]  >  install defaults  >  provider defaults
```

The `[llm]` section (defaults in `etc/config.defaults.toml`):

```toml
[llm]
provider         = ""   # openai, anthropic, groq, openrouter, ollama, google, unsloth
model            = ""   # model name (provider default when empty, if any)
base_url         = ""   # endpoint base URL (provider default when empty, if any)
api_key          = ""   # API key (per-provider env fallback when empty)
api_style        = ""   # unsloth only: "openai" or "anthropic"
verification_model = "" # model for verification agents (stage 5: verify)
```

`hive doctor` reports the resolved provider/model and where the key came
from (env var name or config) — never the key itself, on every
surface: `hive config show`/`get` mask it, the dashboard strips it
from `/api/config`, and only the source label is ever printed.

## Registered providers

| Provider | Wire format | Default base URL | Key env fallback | Key required |
|---|---|---|---|---|
| `openai` | OpenAI `/chat/completions` | `https://api.openai.com/v1` | `OPENAI_API_KEY` | yes |
| `anthropic` | Anthropic `/v1/messages` | `https://api.anthropic.com` | `ANTHROPIC_API_KEY` | yes |
| `groq` | OpenAI `/chat/completions` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` | yes |
| `openrouter` | OpenAI `/chat/completions` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | yes |
| `ollama` | OpenAI `/chat/completions` | `http://127.0.0.1:11434/v1` | — | no |
| `google` | Gemini `:generateContent` | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY` | yes |
| `unsloth` | OpenAI **or** Anthropic (you choose) | — (operator-supplied) | `UNSLOTH_API_KEY` | yes |

Key resolution per value: `HIVE_API_KEY` > `[llm].api_key` > the
provider's env var.

## unsloth

unsloth is a first-class named provider for its hosted/fine-tuned-model
endpoints, which speak either the OpenAI-style or the Anthropic-style
API. `provider = "unsloth"` plus `api_style` names the wire format;
`base_url` and the key are always operator-supplied.

OpenAI-style endpoint:

```toml
[llm]
provider  = "unsloth"
api_style = "openai"
base_url  = "https://your-unsloth-endpoint.example/v1"
model     = "your-model-id"
api_key   = "sk-..."
```

Anthropic-style endpoint:

```toml
[llm]
provider  = "unsloth"
api_style = "anthropic"
base_url  = "https://your-unsloth-endpoint.example"
model     = "your-model-id"
api_key   = "sk-..."
```

Equivalently via env — for ONE-SHOT runs, export them in your
interactive shell (the exports cover that shell and its children
only):

```bash
export HIVE_PROVIDER=unsloth
export HIVE_API_STYLE=anthropic        # or openai
export HIVE_API_BASE=https://your-unsloth-endpoint.example
export HIVE_MODEL=your-model-id
export UNSLOTH_API_KEY=sk-...          # HIVE_API_KEY also works
```

`~/.config/hive/env.sh` is for shell-level daemon env only (PATH
additions, GITHUB_TOKEN). Do not place LLM settings there: every
resolver reads [llm] from config.toml, and doctor's D1 check
warns when a retired LLM var sits in env.sh (the
unconfigured-provider diagnostic cross-references it).

If `api_style` is missing or invalid, the harness warns and the resolved
style is left to detection — set it explicitly.

## Verification model

Verification agents (stage 5: verify) do the most cognitively demanding
work — reviewing diffs, checking logic, assessing correctness. Point a
stronger model at that stage with `verification_model` (or
`HIVE_VERIFICATION_MODEL`); every other agent keeps the default model.

## Failure behavior

- No provider configured: the harness exits immediately with one
  actionable line naming what to set and where.
- Configured but unreachable: the same, with the URL and HTTP status.
- Provider failures report the provider, the base URL attempted, the
  HTTP status, and a truncated response body.

## HIVE_THINKING — per-role thinking/effort adjuster

The harness sends llama.cpp thinking switches per agent role via `chat_template_kwargs` (Qwen-style `enable_thinking`). Resolution: the `HIVE_THINKING` env var (off | low | high) wins; otherwise the per-role `[thinking]` section (keyed on the agent name — the dashboard's per-role dropdowns); otherwise `[verification] thinking` for verification agents; otherwise `[runtime] thinking` (default `low` — the dashboard's link checkbox writes it together with the per-role keys); otherwise the per-role table in `lib/core/agent-harness.py` (`THINKING_BY_AGENT`); otherwise `off`.

- `off` — `enable_thinking: false` (measured on the field box: 0 reasoning tokens, ~3x fewer completion tokens)
- `low` — `enable_thinking: true` + `thinking_budget: 2048` (bounded; degrades to unbounded if the server ignores the budget)
- `high` — `enable_thinking: true` unbounded

Defaults: `verification-ic` / `verification-ic-admin` = high (reviews logic and diffs), `ic-admin` = low (deliverable writing, the turn-heavy cost center — 640f LLM calls in the 2026-12-16 overnight run), everything else = off. Non-openai wire dialects ignore the knob. Each run emits a `thinking-resolved` system event in its stream so the resolved level is visible.

### Thinking per role — the `[thinking]` section

The Config tab's **Thinking per role** dropdowns write the `[thinking]` config section, keyed on agent names (`HIVE_AGENT`: `ceo`, `vp-legal`, `ic-admin`, `verification-ic`, …). Values are `off` | `low` | `high`; the dashboard always renders a real level (low when a role has no key yet) and writes the key on the next save, so the config converges to explicit per-role values. An empty value in the file (a manual edit) still falls through: `[verification].thinking` for verification agents, then `[runtime].thinking`, then the built-in role table. This is the most specific config layer: it beats the global `thinking (global)` knob and the verification profile for the role it names, so per-role exceptions compose with any global setting (e.g. global `high` + `ic-admin = off`). The **Link all thinking levels** checkbox replaces the old global thinking dropdown: while ticked, changing any thinking dropdown (a per-role row or the verification profile) sets them all *and* the global default, so saving writes one level to every key. The checkbox itself is an editing aid, not a config value (unticked on every render).

The roster is open-ended — any agent name is a valid key, so the A1 unknown-key validation exempts this section's keys (`OPEN_VALUE_SECTIONS` in `lib/core/llm_providers.py`; a typo'd *section* still fails doctor). The dashboard renders one row per roster agent plus the three table roles, so a new department's VP gets a dropdown as soon as it spawns. `HIVE_THINKING` (env) still wins over everything, per run.

### The `[verification]` profile — a separate LLM layer for verification

Verification can run a different provider, model, endpoint and thinking level than everyone else: the `[verification]` config section (dashboard Config tab → **Verification overrides** group) carries `provider`, `model`, `base_url`, `api_key`, `api_style`, `thinking` and `max_turns`. Non-empty fields override the default `[llm]`/`[runtime]` layer for verification agents only; empty fields inherit, so a partial profile (e.g. just `model` + `thinking`) carries the rest over — the default/verification thinking split is any combination (`high`/`low`, `low`/`off`, …). Model precedence: `HIVE_VERIFICATION_MODEL` env > `[verification].model` > legacy `[llm].verification_model`. `agent-spawn.sh` exports the profile's endpoint fields as `HIVE_*` env (the harness resolver already ranks env above config); `max_turns` (0 = inherit) applies to verification agents through `_resolve_max_turns`. No other agent reads the section.


## Listing available models

`hive llm models` asks the configured endpoint which models it serves
(`GET {base_url}/models`, same resolver path as `llm test`) and prints
one ID per line (`--json` for the machine shape). Flags:

- `--section verification` — probe the `[verification]` endpoint (empty
  fields inherit the main connection, same precedence as agent spawns)
- `--base-url URL` / `--api-key KEY` / `--api-style STYLE` — probe a
  config that has not been saved yet

The dashboard's Config tab uses this through `POST /api/config/models`
(the dashboard spawns `lib/tools/llm-models.sh` directly — no MCP hop):
the model field is a dropdown of the endpoint's advertised IDs, and it
stays freely typeable because backends like Unsloth download and serve
models they do not advertise. Provider and api_style are dropdowns; a
saved value outside the known list still renders (marked custom) so a
working config is never silently changed.
