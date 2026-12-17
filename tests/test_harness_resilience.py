"""F5/F6 (2026-11-06 field run) + M1 (2026-12-14 field report): LLM endpoint resilience.

The test company's power went out mid-sprint, killing the LLM server while
the laptop running hive stayed up. Two hive-side weaknesses surfaced:

F5: `hive llm test` sent max_tokens=16. Thinking models (Qwen3 family)
spend that budget on their reasoning prefix and come back with EMPTY
content — a perfectly healthy endpoint then produced a misleading
"empty reply - endpoint answered but returned no content" warning at
startup while every subsequent agent call worked fine.

F6: the harness LLM retry used one 120s timeout for connect+read and NO
backoff after timeouts. After the outage (endpoint black-holing), the
first failed spawn took ~5 minutes before it was even counted by the
outage circuit breaker. Now: short connect timeout, long read/generation
timeout (both env-overridable), and backoff between timed-out attempts.
"""
import importlib.util
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load_harness():
    """agent-harness.py has a dash — load it by file path."""
    spec = importlib.util.spec_from_file_location(
        "hive_agent_harness", REPO / "lib" / "core" / "agent-harness.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hive_agent_harness"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_llm_cmd():
    spec = importlib.util.spec_from_file_location(
        "hive_llm_cmd", REPO / "lib" / "hive_cli" / "commands" / "llm.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hive_llm_cmd"] = mod
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _ThinkingStubHandler(BaseHTTPRequestHandler):
    """F5: simulates a thinking model. If the requested max_tokens is too
    small, the reasoning prefix consumes the whole budget and `content`
    comes back empty (exactly what the Qwen3.6 endpoint did with 16)."""

    payloads = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        _ThinkingStubHandler.payloads.append(body)
        budget = int(body.get("max_tokens", 0))
        content = "" if budget < 64 else "OK"
        payload = json.dumps({
            "model": "stub",
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": min(budget, 8),
                      "total_tokens": 18},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


def test_llm_test_budget_survives_thinking_models(tmp_path, monkeypatch, capsys):
    """F5: the preflight must request enough tokens for a reasoning prefix,
    or thinking models report a healthy endpoint as an 'empty reply'."""
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _ThinkingStubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _ThinkingStubHandler.payloads.clear()
    try:
        monkeypatch.setenv("HIVE_PROVIDER", "openai")
        monkeypatch.setenv("HIVE_API_KEY", "test")
        monkeypatch.setenv("HIVE_MODEL", "stub")
        monkeypatch.setenv("HIVE_API_BASE", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("COMPANY_DIR", str(tmp_path))
        llm_cmd = _load_llm_cmd()
        rc = llm_cmd._llm_test()
    finally:
        server.shutdown()
    out = capsys.readouterr().out
    assert _ThinkingStubHandler.payloads, "no LLM request was sent"
    budget = int(_ThinkingStubHandler.payloads[-1].get("max_tokens", 0))
    assert budget >= 64, (
        f"llm test requested max_tokens={budget} — a thinking model's "
        f"reasoning prefix consumes that and returns empty content")
    assert rc == 0, f"llm test failed: {out}"
    assert "empty reply" not in out, (
        f"healthy endpoint flagged as empty reply: {out}")


class _HangingHandler(BaseHTTPRequestHandler):
    """F6: accepts the TCP connection but never answers — a black-holing
    endpoint (what a LAN looks like right after the remote box loses
    power)."""

    def do_POST(self):
        time.sleep(30)

    def log_message(self, *a):
        pass


def test_llm_retry_bounded_with_env_timeouts(monkeypatch):
    """F6: a dead endpoint must fail in bounded time with backoff — not
    burn the full default 120s per attempt (the field run's first failed
    spawn took 308s before counting toward the outage breaker)."""
    if os.environ.get("HIVE_NO_NETWORK_TESTS"):
        import pytest
        pytest.skip("network tests disabled")
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _HangingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HIVE_LLM_CONNECT_TIMEOUT", "1")
        monkeypatch.setenv("HIVE_LLM_READ_TIMEOUT", "2")
        harness = _load_harness()
        t0 = time.monotonic()
        result = harness.call_llm_api(
            [{"role": "user", "content": "ping"}],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="stub", retries=3)
        elapsed = time.monotonic() - t0
    finally:
        server.shutdown()
    assert result.get("ok") is False, result
    err = result.get("error", "")
    assert "after 3 attempts" in err, err
    # 3 read timeouts (2s each) + backoff sleeps (1s + 2s) => ~9s.
    # Pre-F6 this path had no env override and no timeout backoff: with
    # defaults it would take ~6 minutes.
    assert elapsed < 45, f"retry loop took {elapsed:.0f}s — not bounded"
    assert elapsed >= 3.0, (
        f"no backoff between timed-out attempts (elapsed {elapsed:.1f}s)")


# ---------------------------------------------------------------------------
# M1 (2026-12-14 field report): the timeout measured TOTAL reply time, not
# silence. The LLM serves at 30-40 t/s, so a long reply legitimately takes
# minutes to generate — and a non-streaming client sees ZERO bytes until
# completion, so any reply over the read-timeout budget was killed
# mid-generation ("HTTP 0: request timed out"), retried from scratch,
# and the outage breaker halted a perfectly healthy company overnight.
# The openai-style path now streams (SSE): the budget is the gap BETWEEN
# chunks. Die on 2 minutes of silence — never on 2 minutes of a slow but
# alive reply.
# ---------------------------------------------------------------------------


class _SlowSSEHandler(BaseHTTPRequestHandler):
    """M1: the field scenario — a HEALTHY endpoint whose single reply takes
    longer than the timeout budget. stream:true requests get SSE deltas
    every `gap` seconds (total ~1.2s); stream:false requests stay completely
    silent for `total_delay` and then answer in one shot — exactly what a
    non-streaming server does while generating, which is what the old
    client timed out on."""

    payloads = []
    gap = 0.3
    total_delay = 1.5

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        _SlowSSEHandler.payloads.append(body)
        self.send_response(200)
        if body.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for word in ("alpha ", "beta ", "gamma ", "delta "):
                chunk = {"model": "stub",
                         "choices": [{"delta": {"content": word}}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
                time.sleep(_SlowSSEHandler.gap)
            final = {"model": "stub", "choices": [],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 4,
                               "total_tokens": 9}}
            self.wfile.write(f"data: {json.dumps(final)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            time.sleep(_SlowSSEHandler.total_delay)
            payload = json.dumps({
                "model": "stub",
                "choices": [{"message": {"role": "assistant",
                                         "content": "alpha beta gamma delta "}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 4,
                          "total_tokens": 9},
            }).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def log_message(self, *a):
        pass


class _StallingSSEHandler(BaseHTTPRequestHandler):
    """M1: sends ONE delta, then goes silent forever — a true stall (the
    server wedged mid-generation). The silence budget must kill this."""

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {"model": "stub", "choices": [{"delta": {"content": "hi "}}]}
        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.flush()
        time.sleep(60)

    def log_message(self, *a):
        pass


def _stub_env(monkeypatch, port, tmp_path=None, **extra):
    monkeypatch.setenv("HIVE_PROVIDER", "openai")
    monkeypatch.setenv("HIVE_API_KEY", "test")
    monkeypatch.setenv("HIVE_MODEL", "stub")
    monkeypatch.setenv("HIVE_API_BASE", f"http://127.0.0.1:{port}/v1")
    if tmp_path is not None:
        monkeypatch.setenv("COMPANY_DIR", str(tmp_path))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def test_slow_but_streaming_reply_survives(tmp_path, monkeypatch):
    """M1 regression: the reply's TOTAL time exceeds the timeout budget but
    tokens keep arriving — the old non-streaming client killed this (HTTP 0
    'request timed out' ×3 → breaker → overnight halt on a healthy
    endpoint). With SSE the budget is the inter-chunk gap: the reply
    completes, deltas reassemble, usage rides the final chunk."""
    if os.environ.get("HIVE_NO_NETWORK_TESTS"):
        import pytest
        pytest.skip("network tests disabled")
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _SlowSSEHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _SlowSSEHandler.payloads.clear()
    try:
        _stub_env(monkeypatch, port, tmp_path,
                  HIVE_LLM_READ_TIMEOUT="1")  # 1s SILENCE budget
        harness = _load_harness()
        t0 = time.monotonic()
        result = harness.call_llm_api(
            [{"role": "user", "content": "long reply"}],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="stub", retries=2)
        elapsed = time.monotonic() - t0
    finally:
        server.shutdown()
    assert _SlowSSEHandler.payloads, "no request was sent"
    assert _SlowSSEHandler.payloads[-1].get("stream") is True, (
        "openai-style path must request SSE streaming (M1)")
    assert _SlowSSEHandler.payloads[-1].get("stream_options", {}).get(
        "include_usage") is True, "usage must ride the final stream chunk"
    assert result.get("ok") is True, result
    assert result.get("content") == "alpha beta gamma delta ", result
    assert result.get("usage", {}).get("total_tokens") == 9, result
    # The stream spanned 4 chunk gaps (~1.2s) — LONGER than the 1s budget.
    # Under the old total-time semantics this request was a timeout.
    assert elapsed >= 1.0, f"stream finished suspiciously fast ({elapsed:.2f}s)"


def test_silence_mid_stream_kills_the_attempt(monkeypatch):
    """M1: a true stall (one delta, then nothing) must still die — on the
    SILENCE budget, with an error that names the stall, so field diagnosis
    never again reads 'request timed out' for a healthy server."""
    if os.environ.get("HIVE_NO_NETWORK_TESTS"):
        import pytest
        pytest.skip("network tests disabled")
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _StallingSSEHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _stub_env(monkeypatch, port, HIVE_LLM_READ_TIMEOUT="1")
        harness = _load_harness()
        t0 = time.monotonic()
        result = harness.call_llm_api(
            [{"role": "user", "content": "ping"}],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="stub", retries=1)
        elapsed = time.monotonic() - t0
    finally:
        server.shutdown()
    assert result.get("ok") is False, result
    err = result.get("error", "")
    assert "silent" in err, f"error must name the silence stall: {err}"
    assert elapsed < 15, f"stall took {elapsed:.0f}s to kill — budget not honored"


def test_plain_json_fallback_when_server_ignores_stream(monkeypatch):
    """A compat server or buffering proxy that answers stream:true with a
    plain JSON body must still parse — streaming is an optimization, never
    a hard requirement on the peer."""
    if os.environ.get("HIVE_NO_NETWORK_TESTS"):
        import pytest
        pytest.skip("network tests disabled")
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _ThinkingStubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _ThinkingStubHandler.payloads.clear()
    try:
        _stub_env(monkeypatch, port)
        harness = _load_harness()
        result = harness.call_llm_api(
            [{"role": "user", "content": "hi"}],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="stub", retries=1)
    finally:
        server.shutdown()
    assert _ThinkingStubHandler.payloads, "no request was sent"
    assert _ThinkingStubHandler.payloads[-1].get("stream") is True
    assert result.get("ok") is True, result
    assert result.get("content") == "OK", result


def test_stream_escape_hatch_env(monkeypatch):
    """HIVE_LLM_STREAM=0 forces the legacy non-streaming POST — the escape
    hatch for a peer that mishandles SSE."""
    if os.environ.get("HIVE_NO_NETWORK_TESTS"):
        import pytest
        pytest.skip("network tests disabled")
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _ThinkingStubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _ThinkingStubHandler.payloads.clear()
    try:
        _stub_env(monkeypatch, port, HIVE_LLM_STREAM="0")
        harness = _load_harness()
        result = harness.call_llm_api(
            [{"role": "user", "content": "hi"}],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="stub", retries=1)
    finally:
        server.shutdown()
    assert _ThinkingStubHandler.payloads, "no request was sent"
    assert "stream" not in _ThinkingStubHandler.payloads[-1], (
        "HIVE_LLM_STREAM=0 must suppress the stream flag")
    assert result.get("ok") is True, result
    assert result.get("content") == "OK", result


class TestThinkingAdjuster:
    """2026-12-16: per-role thinking level (HIVE_THINKING / HIVE_AGENT)."""

    def _harness(self):
        import importlib.util
        modname = "hive_agent_harness"
        if modname in sys.modules:
            return sys.modules[modname]
        spec = importlib.util.spec_from_file_location(
            modname, REPO / "lib" / "core" / "agent-harness.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_role_table_defaults(self, monkeypatch):
        # Shipped default: [runtime] thinking = "low" in
        # etc/config.defaults.toml is an ACTUAL value that beats the
        # per-role table — the dashboard shows the level the harness
        # really resolves (what-you-see-is-what-you-get).
        h = self._harness()
        assert h.resolve_thinking(agent="verification-ic") == "low"
        assert h.resolve_thinking(agent="ic-engineer") == "low"
        # With the config layers blank (a manual thinking = "" in the
        # user config), the per-role table is still the fallback.
        monkeypatch.setattr(h, "_config_value", lambda *a, **k: "")
        monkeypatch.setattr(h, "_verification_config", lambda *a, **k: "")
        monkeypatch.setattr(h, "_runtime_config", lambda *a, **k: "")
        assert h.resolve_thinking(agent="verification-ic") == "high"
        assert h.resolve_thinking(agent="verification-ic-admin") == "high"
        assert h.resolve_thinking(agent="ic-admin") == "low"
        assert h.resolve_thinking(agent="ic-engineer") == "off"
        assert h.resolve_thinking(agent=None) == "off"

    def test_env_override_wins(self):
        h = self._harness()
        assert h.resolve_thinking(agent="ic-admin", explicit="high") == "high"
        assert h.resolve_thinking(agent="verification-ic", explicit="off") == "off"

    def test_invalid_env_falls_back_to_default(self):
        h = self._harness()
        assert h.resolve_thinking(agent="ic-admin", explicit="yolo") == "off"
