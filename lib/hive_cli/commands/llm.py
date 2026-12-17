"""hive llm — LLM usage (stats/tail) + endpoint test.

Usage lives in .company/logs/llm-usage.log (B2: the retired llm-tiny.log
was renamed; readers accept both names for one release).
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hive_cli import present


def _company_dir() -> Path:
    cd = os.environ.get("COMPANY_DIR")
    if cd:
        return Path(cd)
    return Path.cwd() / ".company"


def _key_source_label(resolved) -> str:
    """B1: how the key was obtained — a LABEL only, never the value."""
    if resolved.key_from_env:
        return f"from env {resolved.key_from_env}"
    if resolved.key_in_config:
        return "from config [llm].api_key"
    return "none (keyless endpoint)" if not resolved.needs_key else "none"


_TEST_RECORD: dict = {}


def _save_llm_test(rc: int) -> int:
    """C2: persist the latest `hive llm test` result to
    .company/state/llm-test.json so the dashboard's Config panel can show
    the last run's outcome + timestamp. Best-effort: never changes rc."""
    rec = dict(_TEST_RECORD)
    rec["ok"] = (rc == 0)
    # Item 12: reply: "" with ok: true was a silent yellow light. Keep
    # ok (the endpoint answered) but record the warning so the
    # dashboard's Config panel can show it.
    if rc == 0 and not (rec.get("reply") or "").strip():
        rec["warning"] = "empty reply - endpoint answered but returned no content"
    try:
        from datetime import datetime, timezone
        rec["ts"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        company = Path(os.environ.get("COMPANY_DIR") or (Path.cwd() / ".company"))
        if company.is_dir():
            state = company / "state"
            state.mkdir(parents=True, exist_ok=True)
            import json as _json
            (state / "llm-test.json").write_text(_json.dumps(rec, indent=2))
    except Exception:
        pass
    return rc


def _llm_test() -> int:
    """B1: one small round trip through the exact resolver path the harness
    uses (llm_providers.resolve + its wire builders). Prints provider,
    model, base_url, the key's source label (never the key), latency, and
    the model's first reply line; exits 0/1. A dead endpoint is a 2-second
    discovery instead of a 20-agent-turn one."""
    import json as _json
    import time
    import urllib.error
    import urllib.request
    from hive_paths import core_dir
    core = core_dir()
    if str(core) not in sys.path:
        sys.path.insert(0, str(core))
    import llm_providers

    env = dict(os.environ)
    resolved = llm_providers.resolve(env=env)
    if not resolved.is_configured:
        # T2 (0.19): the call site was the stutter — the shared hint
        # already opens with "unconfigured —" (byte-identical for the
        # doctor/harness/start consumers; the fix is HERE, not in
        # llm_providers.py), so the old prefix read "LLM unconfigured
        # — unconfigured — edit the [llm] section of ...".
        print(f"llm test: {llm_providers.unconfigured_hint(env=env)}")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider="", model="", base_url="",
                            key_source="", latency_ms=None, reply="",
                            error="LLM unconfigured")
        return 1
    for w in resolved.warnings:
        print(f"  warning: {w}")

    url = llm_providers.endpoint_url(resolved.base_url, resolved.api_style,
                                     resolved.model)
    if not url:
        print(f"llm test: FAIL — cannot derive request URL "
              f"(api_style={resolved.api_style or '?'}, "
              f"base_url={resolved.base_url or '?'}, "
              f"model={resolved.model or '?'})")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                            base_url=resolved.base_url or "",
                            key_source=_key_source_label(resolved),
                            latency_ms=None, reply="",
                            error="cannot derive request URL")
        return 1
    headers = llm_providers.build_headers(resolved.api_style, resolved.api_key,
                                          provider=resolved.provider)
    # F5: max_tokens must leave room for a reasoning prefix. Thinking
    # models (Qwen3 family) emit reasoning tokens before content; a 16-token
    # budget got fully consumed by the prefix and came back with empty
    # content — a healthy endpoint then produced a misleading "empty reply"
    # warning at startup (field run 2026-11-06: llm-test.json said ok:true +
    # 'empty reply' while every subsequent agent call worked fine).
    payload = llm_providers.build_payload(
        resolved.api_style, [{"role": "user", "content": "Reply with the single word OK."}],
        resolved.model, temperature=0.0, max_tokens=256)

    t0 = time.monotonic()
    try:
        req = urllib.request.Request(
            url, data=_json.dumps(payload).encode(), headers=headers,
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status = e.code
        body = e.read().decode("utf-8", "replace")
        latency_ms = (time.monotonic() - t0) * 1000
        print(f"llm test: FAIL — HTTP {status} from {resolved.base_url}")
        print(f"  response: {body[:300]}")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                            base_url=resolved.base_url or "",
                            key_source=_key_source_label(resolved),
                            latency_ms=round(latency_ms), reply="",
                            error=f"HTTP {status}: {body[:200]}")
        return 1
    except Exception as e:
        latency_ms = (time.monotonic() - t0) * 1000
        print(f"llm test: FAIL — {resolved.base_url}: {type(e).__name__}: {e}")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                            base_url=resolved.base_url or "",
                            key_source=_key_source_label(resolved),
                            latency_ms=round(latency_ms), reply="",
                            error=f"{resolved.base_url}: {type(e).__name__}: {e}")
        return 1
    latency_ms = (time.monotonic() - t0) * 1000

    print("LLM test — one-shot round trip")
    print(f"  provider: {resolved.provider or '(detected)'}")
    print(f"  model:    {resolved.model or '(default)'}")
    print(f"  base_url: {resolved.base_url}")
    print(f"  key:      {_key_source_label(resolved)}")
    print(f"  latency:  {latency_ms:.0f} ms (HTTP {status})")

    try:
        data = _json.loads(body)
    except _json.JSONDecodeError:
        print(f"llm test: FAIL — endpoint at {resolved.base_url} returned "
              f"non-JSON: {body[:200]}")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                            base_url=resolved.base_url or "",
                            key_source=_key_source_label(resolved),
                            latency_ms=round(latency_ms), reply="",
                            error=f"non-JSON response: {body[:200]}")
        return 1
    parsed = llm_providers.parse_response_body(resolved.api_style, data)
    if not parsed.get("ok"):
        print(f"llm test: FAIL — {parsed.get('error', 'no content in response')}")
        _TEST_RECORD.clear()
        _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                            base_url=resolved.base_url or "",
                            key_source=_key_source_label(resolved),
                            latency_ms=round(latency_ms), reply="",
                            error=parsed.get("error", "no content in response"))
        return 1
    first_line = (parsed.get("content") or "").strip().splitlines() or [""]
    print(f"  reply:    {first_line[0][:200]}")
    if not first_line[0].strip():
        # Item 12: an empty reply is not a clean PASS - the endpoint
        # answered but gave nothing back. Keep rc 0 (the endpoint works)
        # but say so, and flag the persisted record below.
        print("  WARNING:  empty reply - endpoint answered with no content")
    print("RESULT: PASS")
    _TEST_RECORD.clear()
    _TEST_RECORD.update(provider=resolved.provider or "", model=resolved.model or "",
                        base_url=resolved.base_url or "",
                        key_source=_key_source_label(resolved),
                        latency_ms=round(latency_ms),
                        reply=first_line[0][:200], error="")
    return 0


def _usage_log_path(cd: Path) -> Path | None:
    """B2: the usage log is llm-usage.log; a legacy llm-tiny.log (pre-rename
    workspaces) is still read for one release — new name wins if both exist."""
    new = cd / "logs" / "llm-usage.log"
    if new.is_file():
        return new
    legacy = cd / "logs" / "llm-tiny.log"
    if legacy.is_file():
        return legacy
    return None


def _models(args) -> int:
    """List the model IDs the configured endpoint advertises (GET /models).

    Same resolver path as `llm test` (llm_providers.resolve + its wire
    builders), so what the Config tab offers is what the harness would
    talk to. --section verification overlays the [verification] endpoint
    fields (empty = inherit the main one); --base-url / --api-key /
    --api-style override everything for probing a config that has not
    been saved yet — the dashboard's Config tab passes the just-typed
    values through POST /api/config/models.
    """
    import json as _json
    import urllib.error
    import urllib.request
    from hive_paths import core_dir
    core = core_dir()
    if str(core) not in sys.path:
        sys.path.insert(0, str(core))
    import llm_providers

    env = dict(os.environ)
    resolved = llm_providers.resolve(env=env)
    base_url = resolved.base_url
    api_style = resolved.api_style
    api_key = resolved.api_key
    provider = resolved.provider

    if (getattr(args, "section", "") or "") == "verification":
        try:
            vcfg = llm_providers.load_config(None, env=env).get("verification", {}) or {}
        except Exception:
            vcfg = {}
        for k in ("base_url", "api_style", "api_key"):
            v = str(vcfg.get(k) or "").strip()
            if v:
                if k == "base_url":
                    base_url = v
                elif k == "api_style":
                    api_style = v
                else:
                    api_key = v
    if (getattr(args, "base_url", "") or "").strip():
        base_url = args.base_url.strip()
    if (getattr(args, "api_style", "") or "").strip():
        api_style = args.api_style.strip()
    if (getattr(args, "api_key", "") or "").strip():
        api_key = args.api_key.strip()

    def fail(msg: str) -> int:
        if getattr(args, "json", False):
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            print(f"llm models: {msg}", file=sys.stderr)
        return 1

    if not base_url:
        return fail("no base_url configured — set [llm].base_url first")

    b = base_url.rstrip("/")
    if api_style == "anthropic":
        url = (b if b.endswith("/v1") else b + "/v1") + "/models"
    else:
        url = b + "/models"  # openai dialect (and the generic probe)
    headers = llm_providers.build_headers(api_style, api_key, provider=provider)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = _json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return fail(f"HTTP {e.code} from {url}")
    except Exception as e:  # URLError, timeout, decode — one shape out
        return fail(f"{url} unreachable: {e}")

    models = []
    if isinstance(data, dict):
        for m in data.get("data") or []:          # openai + anthropic shape
            if isinstance(m, dict) and m.get("id"):
                models.append(str(m["id"]))
        for m in data.get("models") or []:        # gemini shape
            if isinstance(m, dict) and m.get("name"):
                models.append(str(m["name"]).split("/", 1)[-1])
    elif isinstance(data, list):
        for m in data:
            if isinstance(m, str):
                models.append(m)
    models = sorted(dict.fromkeys(models))
    if getattr(args, "json", False):
        print(_json.dumps({"ok": True, "models": models,
                           "base_url": base_url, "count": len(models)}))
    else:
        for m in models:
            print(m)
        if not models:
            print("llm models: endpoint reachable but advertised no models"
                  " — you can still type a model name", file=sys.stderr)
    return 0


def handle(args) -> int:
    if args.action == "test":
        return _save_llm_test(_llm_test())
    if args.action == "models":
        return _models(args)
    cd = _company_dir()
    log_path = _usage_log_path(cd)
    if log_path is None and not cd.is_dir():
        # T2 (0.19): a directory with no .company at all is an ERROR —
        # the old message gave one rc-1 sentence to two different
        # states (the conflated pair the 0.17 T3 family split for
        # status/roster). A workspace that has simply never called the
        # LLM is below: a healthy, expected state.
        msg = "not a hive project root — no .company here; run 'hive init'"
        if getattr(args, "json", False):
            print(present.envelope({"ok": False, "exit_code": 1,
                                    "stderr": msg, "data": None}))
        else:
            print(msg, file=sys.stderr)
        return 1
    log_missing = log_path is None
    if log_missing:
        # the log the company's first call will create; stats --json
        # prints the zero document for this path (one contract: no
        # calls = the zero document, whether or not the file exists)
        log_path = cd / "logs" / "llm-usage.log"

    entries = []
    if not log_missing:
        with log_path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

    if args.action == "tail":
        if not entries:
            # T2 (0.19): the silent-empty hole — an empty or not-yet-
            # created log printed NOTHING with rc 0, while stats on the
            # same state printed its zero face. Visible, not silent
            # (the 0.17 T3 family), both actions.
            if log_missing:
                print(f"No LLM calls recorded yet — the usage log "
                      f"({log_path}) appears after the company's first call.")
            else:
                print("No LLM calls recorded — the usage log is empty.")
            return 0
        for e in entries[-args.n:]:
            ts = e.get("ts", "?")
            caller = e.get("caller", "unknown")
            mode = e.get("mode", "?")
            resp = (e.get("response", "") or "")[:80]
            print(f"{ts:<22} {caller:<40} {mode:<8} → {resp}")
        return 0

    # stats — B2 (0.9.0): windowed totals with token + cost accounting.
    window = getattr(args, "window", "24h") or "24h"
    if window not in ("1h", "24h", "7d", "all"):
        print(f"ERROR: --window must be 1h, 24h, 7d, or all (got {window!r})", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    window_seconds = {"1h": 3600, "24h": 86400, "7d": 7 * 86400}.get(window)
    cutoff = (now - timedelta(seconds=window_seconds)) if window_seconds else None

    calls = 0
    total_tokens = 0
    total_cost = 0.0
    by_caller: Counter = Counter()
    by_mode: Counter = Counter()
    last_call_per_caller: dict = {}
    model_calls: Counter = Counter()
    model_tokens: Counter = Counter()
    model_cost: dict = {}

    for e in entries:
        ts_str = e.get("ts", "")
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except ValueError:
            continue
        if cutoff is not None and ts < cutoff:
            continue
        calls += 1
        caller = e.get("caller", "unknown")
        mode = e.get("mode", "?")
        model = e.get("model", "") or "(unknown)"
        # Backward compat: pre-0.9.0 entries have no cost_usd (and odd ones
        # have no tokens) — both count as 0, never a crash. A present but
        # non-numeric value (e.g. a string) is malformed the same way.
        tokens = e.get("tokens") or 0
        cost = e.get("cost_usd") or 0.0
        try:
            tokens = int(tokens)
        except (TypeError, ValueError):
            tokens = 0
        try:
            cost = float(cost)
        except (TypeError, ValueError):
            cost = 0.0
        total_tokens += tokens
        total_cost += cost
        by_caller[caller] += 1
        by_mode[mode] += 1
        model_calls[model] += 1
        model_tokens[model] += tokens
        model_cost[model] = model_cost.get(model, 0.0) + cost
        if caller not in last_call_per_caller or ts > last_call_per_caller[caller]:
            last_call_per_caller[caller] = ts

    since = cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if cutoff else None

    if getattr(args, "json", False):
        print(json.dumps({
            "log": str(log_path),
            "window": window,
            "since": since,
            "calls": calls,
            "tokens": total_tokens,
            "cost_usd": total_cost,
            "by_model": {
                m: {"calls": model_calls[m], "tokens": model_tokens[m],
                    "cost_usd": round(model_cost.get(m, 0.0), 8)}
                for m in model_calls
            },
            "by_caller": dict(by_caller),
            "by_mode": dict(by_mode),
        }, indent=2))
        return 0

    if log_missing:
        # T2 (0.19): the named absence — a fresh workspace that has
        # never made a call is healthy and expected (exit 0), not the
        # old rc-1 "either/or". The --json face above already printed
        # the zero document for this path.
        print(f"No LLM calls recorded yet — the usage log "
              f"({log_path}) appears after the company's first call.")
        return 0

    window_label = window if window != "all" else "all (entire log)"
    print(f"llm usage — log at {log_path}")
    print(f"  window: {window_label}" + (f" (since {since})" if since else ""))
    print(f"    calls:  {calls}")
    print(f"    tokens: {total_tokens}")
    print(f"    cost:   ${total_cost:.6f}")
    print()

    if model_calls:
        print("By model:")
        for m, n in model_calls.most_common():
            print(f"  {n:>4}  {m:<30} tokens={model_tokens[m]:>8}  cost=${model_cost.get(m, 0.0):.6f}")
        print()

    if by_caller:
        print(f"By caller (window {window}):")
        for caller, n in by_caller.most_common():
            last = last_call_per_caller.get(caller)
            ago = ""
            if last:
                d = (now - last).total_seconds()
                ago = f"{int(d)}s ago" if d < 60 else f"{int(d/60)}m ago" if d < 3600 else f"{int(d/3600)}h ago"
            print(f"  {n:>4}  {caller:<45} (last {ago})")
        print()

    if by_mode:
        print(f"By mode (window {window}):")
        for mode, n in by_mode.most_common():
            print(f"  {n:>4}  {mode}")
        print()

    return 0
