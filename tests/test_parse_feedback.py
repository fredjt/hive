"""C2: an unparseable near-miss is fed back, never a success.

The live-run failure: the CEO and vp-hr turns each emitted their first
and only turn with the command in a broken tool-call wrapper (space
inside the tags, no fence). parse_actions matched nothing, the loop hit
the no-actions break, and the runs ended is_error: false, subtype: final
with ZERO actions executed.

Now: when a turn carries a near-miss marker (tool_call-style wrappers,
function= lines, or a bash:/mcp: line inside a malformed fence) but
parse_actions yields zero actions, the loop appends a corrective user
message and continues (emitting a parse-warning stream event); a turn
with genuinely no command intent (plain prose) still ends the run; and
the result event carries num_actions so "completed successfully with
zero actions executed" is checkable by any reader of the stream.
"""
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO / "lib" / "core" / "agent-harness.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location(
        "agent_harness", HARNESS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HARNESS = _load_harness()

# The run's exact failure shape: the command in a tool_call-style
# wrapper with a space inside the tags and no fence at all.
BROKEN_WRAPPER = (
    "Let me check the configuration file.\n\n"
    "<tool call>\n"
    "bash: cat /tmp/does-not-matter\n"
    "</tool call>\n"
)


# ── Detector unit tests ──────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    # tool_call-style wrappers — any spelling, spaces inside the tags.
    ("I will run it.\n<tool call>\nbash: ls\n</tool call>", True),
    ("<toolcall>bash: ls</toolcall>", True),
    ("<Tool-Call>\nbash: ls\n</Tool-Call>", True),
    ("< /tool_call >", True),
    # function= lines (broken tool-call serialization).
    ("function=bash(command=\"ls\")", True),
    ("Sure:\nfunction=mcp__hive__ticket_list()", True),
    # a bash:/mcp: line inside an UNCLOSED fence (odd fence count).
    ("Running it:\n```\nbash: ls", True),
    ("```\nmcp: ticket_list()", True),
    # an UNCLOSED standard fence (item 1's form: the ```bash/```mcp
    # language tag after the last marker) — the field run's dropped
    # turns used exactly this shape, malformed.
    ("Running it:\n```bash\ncat /etc/hosts", True),
    ("```mcp\nticket_list(dept=\"hr\")", True),
    # plain prose — genuinely no command intent — must NOT match.
    ("All done with the analysis. No further action needed.", False),
    ("I reviewed the code and found nothing wrong.", False),
    # a well-formed bare fence PARSERSES (C1) — the detector must not
    # flag it (the near-miss branch is only reached on zero actions).
    ("```\nbash: ls\n```", False),
    # a well-formed fenced CODE SAMPLE (even fence count, no keyword).
    ("Example:\n```\nprint(1)\n```\nDone.", False),
])
def test_near_miss_detector(text, expected):
    assert HARNESS._near_miss_command_intent(text) is expected, text


# ── End-to-end: the loop feeds the correction back ───────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _final(content):
    return {
        "id": "chatcmpl-c2", "object": "chat.completion",
        "created": int(time.time()), "model": "stub",
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "total_tokens": 15},
    }


class _ResolvingLLM(BaseHTTPRequestHandler):
    """mode 'broken': turn 1 emits the run's exact broken wrapper; after
    the harness feeds back the correction, the next turn emits the
    command in the fence-line form; after its Action results, a
    plain-prose final. mode 'prose': every turn is plain prose (no
    command intent at all)."""
    mode = "broken"
    correct_block = ""
    marker_file = None
    mixed_block = ""
    xml_block = ""
    loop_block = ""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if not hasattr(self.server, "requests"):
            self.server.requests = []
        self.server.requests.append(body)
        text = "\n".join(
            m.get("content", "") for m in body.get("messages", [])
            if isinstance(m.get("content"), str))
        if self.mode == "loop":
            # I2: EVERY turn is the same malformed markup — the model is
            # stuck; the breaker must end the run as a parse loop.
            content = self.loop_block
        elif self.mode == "recover":
            # I2: two malformed turns, then a well-formed fence turn —
            # the streak must RESET on real execution, never trip.
            if "Action results:" in text:
                content = "Done."
            elif len(getattr(self.server, "requests", [])) <= 2:
                content = self.loop_block
            else:
                content = self.correct_block
        elif self.mode == "prose":
            content = ("All done with the analysis. No further action "
                       "needed.")
        elif self.mode == "mixed":
            # G3: a REAL bash block + dropped XML markup in one reply;
            # after its Action results the model finishes.
            if "Action results:" in text:
                content = "Done."
            else:
                content = self.mixed_block
        elif self.mode == "xml":
            # I1: a well-formed tool_call XML turn — parses and executes
            # with zero correction round-trips; then plain prose ends it.
            if "Action results:" in text:
                content = "Done."
            else:
                content = self.xml_block
        elif "I could not parse that command" in text:
            if "Action results:" in text:
                content = "Done."
            else:
                content = self.correct_block
        else:
            content = BROKEN_WRAPPER
        payload = json.dumps(_final(content)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # keep test output quiet
        pass


def _start_stub(handler):
    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", server


def _run_harness(base_url, tmp_path, timeout=60, extra_env=None):
    company = tmp_path / "company"
    company.mkdir(exist_ok=True)
    env = {**os.environ, "HIVE_API_BASE": base_url, "HIVE_MODEL": "stub",
           "COMPANY_DIR": str(company)}
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(HARNESS_PATH), "--no-mcp",
         "--api-base", base_url, "--model", "stub", "--max-turns", "10",
         "--", "Check the configuration."],
        env=env, cwd=str(tmp_path), capture_output=True, text=True,
        timeout=timeout)
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    events = []
    for l in lines:
        try:
            events.append(json.loads(l))
        except json.JSONDecodeError:
            pass
    return proc, events, (lines[-1] if lines else "")


def test_broken_wrapper_is_fed_back_not_success(tmp_path):
    """The run's exact failure: turn 1 in a broken tool-call wrapper.
    The loop must feed the correction (parse-warning event), execute the
    corrected command on the next turn, and the result must carry
    num_actions >= 1 — never a 'successful final answer' with zero
    actions."""
    _ResolvingLLM.mode = "broken"
    marker = tmp_path / "c2-marker.txt"
    _ResolvingLLM.correct_block = (
        "```bash: echo c2-ok > %s```" % shlex.quote(str(marker)))
    _ResolvingLLM.marker_file = marker
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(base_url, tmp_path)
        assert proc.returncode == 0, proc.stderr

        # The correction was fed back: a parse-warning stream event.
        warnings = [e for e in events if e.get("type") == "parse-warning"]
        assert len(warnings) == 1, (
            f"expected exactly one parse-warning, got {warnings}\n"
            f"stream: {proc.stdout[-800:]}")
        assert "tool call" in warnings[0].get("text", "").lower(), warnings[0]

        # The corrected turn's action EXECUTED.
        assert marker.exists(), "the corrected command never executed"
        assert marker.read_text().strip() == "c2-ok"

        # The result reports how much work the run actually did.
        result = json.loads(last)
        assert result.get("type") == "result"
        assert result.get("is_error") is False
        assert result.get("num_actions", 0) >= 1, result
        # Two counted turns (the corrected command executed; the final
        # prose turn ends the run without incrementing) — never the
        # single uncounted zero-action run the live company produced.
        assert result.get("num_turns", 0) >= 2, result
    finally:
        server.shutdown()


def test_plain_prose_final_has_zero_actions(tmp_path):
    """A turn with genuinely no command intent still ends the run — and
    the result event carries num_actions: 0 (checkable by any reader of
    the stream), with no parse-warning (there was nothing to correct)."""
    _ResolvingLLM.mode = "prose"  # every turn: plain prose, no intent
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(base_url, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert not [e for e in events if e.get("type") == "parse-warning"]
        result = json.loads(last)
        assert result.get("is_error") is False
        assert result.get("subtype") == "final"
        assert result.get("num_actions") == 0, result
    finally:
        server.shutdown()


def test_tool_call_xml_turn_executes_without_correction(tmp_path):
    """I1 (field run 2026-12-13: the CEO died at max-turns after 35
    parse-warning round-trips because its model serialized tool calls as
    tool_call XML): a well-formed XML turn must execute as a real action
    with NO parse-warning and no correction feedback — the format is
    accepted, not nudged."""
    _ResolvingLLM.mode = "xml"
    marker = tmp_path / "xml-marker.txt"
    _ResolvingLLM.xml_block = (
        "Let me check the configuration.\n\n"
        "< tool_call>\n"
        "< function=bash>\n"
        "<parameter=echo xml-ok > %s\n"
        "< /parameter>\n"
        "< /function>\n"
        "< /tool_call>"
    ) % shlex.quote(str(marker))
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(base_url, tmp_path)
        assert proc.returncode == 0, proc.stderr
        warnings = [e for e in events if e.get("type") == "parse-warning"]
        assert warnings == [], (
            f"well-formed XML must not earn a parse-warning: {warnings}")
        assert marker.exists(), "the XML block's command never executed"
        assert marker.read_text().strip() == "xml-ok"
        result = json.loads(last)
        assert result.get("type") == "result"
        assert result.get("is_error") is False, result
        assert result.get("subtype") == "final", result
        assert result.get("num_actions", 0) >= 1, result
    finally:
        _ResolvingLLM.mode = "broken"
        server.shutdown()


# The I2 field shape: tool_call markup with NO closing tag at all —
# _tool_call_xml cannot read it, _near_miss flags it, PARSE_CORRECTION is
# fed back, and a stuck model repeats it forever (the CEO's 35-round burn).
STUCK_BLOCK = "< tool_call>\n< function=bash>\n<parameter=echo stuck forever"


def test_parse_loop_breaker_ends_the_run_named(tmp_path):
    """I2 (IT-0003): consecutive zero-action parse failures must abort the
    run as subtype 'parse-loop' (exit 1) — not burn the whole max-turns
    budget and die an opaque 'max-turns' death."""
    _ResolvingLLM.mode = "loop"
    marker = tmp_path / "loop-marker.txt"
    _ResolvingLLM.loop_block = STUCK_BLOCK
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(
            base_url, tmp_path,
            extra_env={"HIVE_PARSE_LOOP_LIMIT": "3"})
        assert proc.returncode == 1, proc.stdout[-400:]
        result = json.loads(last)
        assert result.get("type") == "result"
        assert result.get("is_error") is True
        assert result.get("subtype") == "parse-loop", result
        assert result.get("num_actions", -1) == 0, result
        assert not marker.exists()
        # One parse-warning per stuck turn — the stream names the spelling.
        warnings = [e for e in events if e.get("type") == "parse-warning"]
        assert len(warnings) >= 3, warnings
        assert "tool_call" in warnings[0].get("text", "")
        # The breaker fired AT the limit, not at max-turns (10 in the stub
        # run): 3 correction turns, done.
        assert result.get("num_turns", 99) <= 5, result
    finally:
        server.shutdown()


def test_parse_loop_streak_resets_on_real_execution(tmp_path):
    """I2: the breaker counts CONSECUTIVE failures — two malformed turns
    followed by a well-formed fence turn that executes must NOT trip it
    (the alternating CEO pattern is progress, not a loop)."""
    _ResolvingLLM.mode = "recover"
    marker = tmp_path / "recover-marker.txt"
    _ResolvingLLM.loop_block = STUCK_BLOCK
    _ResolvingLLM.correct_block = (
        "```bash\necho recovered > %s\n```" % shlex.quote(str(marker)))
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(
            base_url, tmp_path,
            extra_env={"HIVE_PARSE_LOOP_LIMIT": "3"})
        assert proc.returncode == 0, proc.stdout[-400:]
        result = json.loads(last)
        assert result.get("is_error") is False, result
        assert result.get("subtype") == "final", result
        assert marker.exists(), "the recovered turn never executed"
        assert marker.read_text().strip() == "recovered"
        assert not [e for e in events
                    if e.get("type") == "result"
                    and e.get("subtype") == "parse-loop"], events
    finally:
        server.shutdown()


def test_mixed_turn_dropped_markup_is_fed_back(tmp_path):
    """G3 (overnight run 2026-12-12: vp-it's turns mixed a real fenced
    block with < tool_call>-style markup): the parseable block executed,
    but the markup portion was dropped IN SILENCE — the model kept
    planning on calls that never ran. The run must emit a parse-warning
    (reason dropped-markup-in-mixed-turn) and feed the model a note
    that the dropped calls did NOT execute."""
    _ResolvingLLM.mode = "mixed"
    marker = tmp_path / "mixed-marker.txt"
    _ResolvingLLM.mixed_block = (
        "Running the check now.\n\n"
        "```bash\necho mixed-turn-ok > %s\n```\n\n"
        "< tool_call>\n< function=mcp>\n"
        '< parameter=name value="ticket_create"\n'
        "</ tool_call>") % shlex.quote(str(marker))
    base_url, server = _start_stub(_ResolvingLLM)
    try:
        proc, events, last = _run_harness(base_url, tmp_path)
        assert proc.returncode == 0, proc.stderr

        # The real block executed; the run did not fail.
        assert marker.exists(), "the fenced bash block never executed"
        assert marker.read_text().strip() == "mixed-turn-ok"
        result = json.loads(last)
        assert result.get("is_error") is False, result
        assert result.get("num_actions", 0) >= 1, result

        # The dropped markup was REPORTED, not swallowed.
        warnings = [e for e in events if e.get("type") == "parse-warning"]
        assert len(warnings) == 1, (
            f"expected one parse-warning, got {warnings}\n{proc.stdout[-600:]}")
        assert warnings[0].get("reason") == "dropped-markup-in-mixed-turn", \
            warnings[0]

        # And the model was told the XML calls did NOT run.
        reqs = getattr(server, "requests", [])
        assert len(reqs) >= 2, "the run stopped before a second turn"
        turn2 = "\n".join(
            m.get("content", "") for m in reqs[1].get("messages", [])
            if isinstance(m.get("content"), str))
        assert "did NOT" in turn2 and "markup" in turn2, turn2[-800:]
        assert "canonical fence form" in turn2, turn2[-800:]
    finally:
        _ResolvingLLM.mode = "broken"
        _ResolvingLLM.mixed_block = ""
        server.shutdown()
