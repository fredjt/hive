"""F1 (overnight run 2026-12-12): the run verdict, not the sandbox noise.

The field failure: every doer/verifier spawn that tripped a single
routine sandbox BLOCK (rm/sed/awk probes are refused pre-execution by
design) came back is_error=true, subtype "sandbox-violation", process
exit 1 — even when the agent had completed its work, committed it, and
signalled exit 0. The runner read exit 1 as "doer crashed", bounced
every finished ticket up to the 5-strike cap, and deferred the whole
sprint's work. Max-turn exhaustion was mislabeled the same way
("sandbox-violation" / "final"), so consumers could not tell a
completed run from a truncated one.

The contract these tests pin:
  * sandbox_blocked alone NEVER fails a run (prose finish AND exit-signal
    finish) — the block count rides in the result note as information.
  * a flagged, unsanctioned .company mutation DOES fail the run
    (subtype "sandbox-violation") — the security boundary is intact.
  * max-turn exhaustion fails with subtype "max-turns" (its own label).
  * a non-zero agent exit fails with subtype "agent-exit-error".
  * the process exit code IS the verdict: 0 for a clean run, 1 for any
    of the error shapes above.
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from stub_llm import StubLLM  # noqa: E402

HARNESS_PATH = REPO / "lib" / "core" / "agent-harness.py"

# A command the sandbox policy refuses pre-execution (rm is on the
# BLOCKED_COMMANDS denylist). The 2026-12-14 allowance exempts rm only
# when every path sits strictly under /tmp/ (scratch), so the target here
# is deliberately OUTSIDE /tmp and stays blocked. Nothing can execute, so
# the path is inert even if the policy ever changes.
BLOCKED_CMD = "rm -rf /hive-verdict-test-nonexistent-dir"


def _completion(content):
    return {
        "id": "chatcmpl-verdict", "object": "chat.completion",
        "created": 0, "model": "stub",
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5,
                  "total_tokens": 10},
    }


def _scripted(responses):
    """A responder that walks ``responses`` in order; the last one
    repeats if the run asks more questions than the script has."""
    state = {"i": 0}

    def responder(body):
        i = min(state["i"], len(responses) - 1)
        state["i"] += 1
        return _completion(responses[i])
    return responder


def _context_script():
    """The field shape: turn 1 emits a command, later turns see its
    action result and finish. ``first`` is turn 1; the finisher is
    whatever ``finish`` returns (a callable of the joined request text,
    or a constant string)."""
    def responder(body):
        text = "\n".join(
            m.get("content", "") for m in body.get("messages", [])
            if isinstance(m.get("content"), str))
        if "Action results:" in text:
            content = FINISH[0] if isinstance(FINISH[0], str) else FINISH[0](text)
        else:
            content = FINISH[1]
        return _completion(content)
    return responder


FINISH = ["Done.", ""]


def _run(tmp_path, responder, max_turns="10", company=None):
    stub = StubLLM(responder)
    try:
        env = {**os.environ,
               "HIVE_API_BASE": stub.base_url,
               "HIVE_MODEL": "stub",
               "COMPANY_DIR": str(company or (tmp_path / "company")),
               "HIVE_INSTALL_DIR": str(REPO),
               "HIVE_ROOT": str(REPO)}
        (company or tmp_path / "company").mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [sys.executable, str(HARNESS_PATH), "--no-mcp",
             "--api-base", stub.base_url, "--model", "stub",
             "--max-turns", max_turns,
             "--", "Do the thing."],
            env=env, cwd=str(tmp_path), capture_output=True, text=True,
            timeout=60)
        lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
        result = None
        if lines:
            try:
                result = json.loads(lines[-1])
            except json.JSONDecodeError:
                pass
        return proc, result
    finally:
        stub.stop()


class TestBlockedCommandsDoNotFailARun:
    """F1 core: a routine policy block is information, never a verdict."""

    def test_completed_prose_run_with_a_block_is_success(self, tmp_path):
        FINISH[0] = "Done — work complete."
        FINISH[1] = "```bash\n" + BLOCKED_CMD + "\n```"
        proc, result = _run(tmp_path, _context_script())
        assert proc.returncode == 0, proc.stderr
        assert result is not None, proc.stdout[-500:]
        assert result["is_error"] is False
        assert result["subtype"] == "final"
        assert result["sandbox_blocked"] == 1
        assert result["sandbox_violations"] == 0
        # the block is still REPORTED — silence would hide policy churn
        assert "1 blocked" in result["result"]

    def test_exit_signal_run_with_a_block_is_success(self, tmp_path):
        # The exit-signal result path (the agent's own `exit 0` block):
        # same contract — the block must not poison it.
        FINISH[0] = "```bash\nexit 0\n```"
        FINISH[1] = "```bash\n" + BLOCKED_CMD + "\n```"
        proc, result = _run(tmp_path, _context_script())
        assert proc.returncode == 0, proc.stderr
        assert result["is_error"] is False
        assert result["subtype"] == "final"
        assert result["sandbox_blocked"] == 1

    def test_many_blocks_still_complete(self, tmp_path):
        # Three consecutive blocked commands, then a prose finish: the
        # block COUNT is information, the verdict stays "final".
        state = {"i": 0}

        def responder(body):
            state["i"] += 1
            if state["i"] <= 3:
                return _completion("```bash\n" + BLOCKED_CMD + "\n```")
            return _completion("Done.")

        proc, result = _run(tmp_path, responder, max_turns="8")
        assert proc.returncode == 0, proc.stderr
        assert result["is_error"] is False
        assert result["subtype"] == "final"
        assert result["sandbox_blocked"] == 3


class TestRealFailuresStillFail:
    """The security boundary and the honest-failure labels are intact."""

    def test_unsanctioned_company_mutation_fails_the_run(self, tmp_path):
        company = tmp_path / "company"
        company.mkdir()
        # A helper script (not `python -c`, not a lib/tools script) that
        # writes .company live state — the snapshot backstop must flag it.
        helper = tmp_path / "rogue_writer.py"
        helper.write_text(
            "import os\n"
            "p = os.path.join(os.environ['COMPANY_DIR'], 'rogue.json')\n"
            "open(p, 'w').write('{}')\n")
        FINISH[0] = "Done."
        FINISH[1] = "```bash\npython3 rogue_writer.py\n```"
        proc, result = _run(tmp_path, _context_script(), company=company)
        assert proc.returncode == 1
        assert result["is_error"] is True
        assert result["subtype"] == "sandbox-violation"
        assert result["sandbox_violations"] == 1
        # flagged, never rolled back (documented G4 behavior)
        assert (company / "rogue.json").exists()

    def test_max_turns_exhaustion_has_its_own_subtype(self, tmp_path):
        # The responder never finishes: every turn is an echo command.
        proc, result = _run(
            tmp_path, lambda body: _completion("```bash\necho hi\n```"),
            max_turns="2")
        assert proc.returncode == 1
        assert result["is_error"] is True
        assert result["subtype"] == "max-turns"
        assert "Reached max turns (2)" in result["result"]

    def test_nonzero_agent_exit_still_fails(self, tmp_path):
        FINISH[0] = "```bash\nexit 3\n```"
        FINISH[1] = "```bash\necho warmup\n```"
        proc, result = _run(tmp_path, _context_script())
        assert proc.returncode == 1
        assert result["is_error"] is True
        assert result["subtype"] == "agent-exit-error"

    def test_clean_run_is_unaffected(self, tmp_path):
        # Regression guard: no sandbox interaction at all — the plain
        # prose finish keeps passing exactly as before.
        proc, result = _run(tmp_path, _scripted(["Done. (stub)"]))
        assert proc.returncode == 0, proc.stderr
        assert result["is_error"] is False
        assert result["subtype"] == "final"
        assert result["sandbox_blocked"] == 0


class _DyingEndpoint(BaseHTTPRequestHandler):
    """G1 stub: request 1 succeeds with a bash block; every LATER request
    answers HTTP 400 (a client error — the harness does not retry it),
    the shape of the overnight run's mid-round LLM server drop."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.server.requests.append(json.loads(self.rfile.read(length) or b"{}"))
        n = len(self.server.requests)
        if n == 1:
            payload = json.dumps(_completion("```bash\nls\n```")).encode()
            self.send_response(200)
        else:
            payload = json.dumps(
                {"error": {"message": "llm server is down"}}).encode()
            self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # keep test output quiet
        pass


class TestMidloopOutageIsAFailure:
    """G1 (overnight run 2026-12-12: the LLM server dropped between
    rounds and the affected harness run still ended subtype "final",
    exit 0 — the runner and the F10 outage breaker saw a COMPLETED run
    over partial work). A mid-loop endpoint death must produce the same
    verdict the turn-0 path returns: is_error, exit 1, subtype
    "llm-unavailable"."""

    def test_midloop_llm_failure_fails_the_run(self, tmp_path):
        company = tmp_path / "company"
        company.mkdir(parents=True, exist_ok=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _DyingEndpoint)
        server.daemon_threads = True
        server.requests = []
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            env = {**os.environ,
                   "HIVE_API_BASE": f"http://127.0.0.1:{port}",
                   "HIVE_MODEL": "stub",
                   "COMPANY_DIR": str(company),
                   "HIVE_INSTALL_DIR": str(REPO),
                   "HIVE_ROOT": str(REPO)}
            proc = subprocess.run(
                [sys.executable, str(HARNESS_PATH), "--no-mcp",
                 "--api-base", env["HIVE_API_BASE"], "--model", "stub",
                 "--max-turns", "10", "--", "Do the thing."],
                env=env, cwd=str(tmp_path), capture_output=True, text=True,
                timeout=60)
            lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
            assert lines, f"no stream output; stderr: {proc.stderr[-400:]}"
            result = json.loads(lines[-1])
            # The process exit code IS the verdict (F1): an error run
            # exits 1 — agent-spawn and the runner propagate it.
            assert proc.returncode == 1, (proc.returncode, proc.stderr[-400:])
            assert result.get("type") == "result", result
            assert result.get("is_error") is True, result
            assert result.get("subtype") == "llm-unavailable", result
            # The partial work is still reported honestly.
            assert result.get("num_turns", 0) >= 1, result
            assert "LLM unavailable" in result.get("result", ""), result
        finally:
            server.shutdown()
