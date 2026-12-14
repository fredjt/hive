"""C1: the harness prompt and the parser agree on the block format.

The drift this release fixes: SYSTEM_PROMPT showed the bare-fence form
(a lone ``` fence with `bash: <cmd>` on the next line) but parse_actions
only accepted the fence-line form (```bash:<cmd>```), so the prompt's own
example parsed to ZERO actions — and two live agent runs ended as
"successful final answers" after their first (and only) turn used the
documented form. Now both forms are accepted for bash: and mcp:, and the
guard below re-parses the SYSTEM_PROMPT text itself so a future edit can
never ship an example the parser does not understand.
"""
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_harness():
    """agent-harness.py has a hyphen in its file name — load it via
    importlib (the same file agent-spawn.sh execs)."""
    spec = importlib.util.spec_from_file_location(
        "agent_harness", REPO / "lib" / "core" / "agent-harness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HARNESS = _load_harness()

MCP_ARGS = {"dept": "it", "type": "bug", "priority": "high"}

BASH_CMD = "echo hello"

# (text, [(type, command-or-name, args-or-None), ...]) — each case must
# parse to EXACTLY the listed actions.
PARSER_CASES = [
    # ── bash: fence-line form (the historically supported one) ──
    ("```bash: echo hello```",
     [("bash", BASH_CMD, None)]),
    ("```bash:echo hello```",
     [("bash", BASH_CMD, None)]),
    # Multi-line heredoc, fence-line form (the documented file-write path).
    ("```bash: cat > /tmp/f << 'EOF'\nline1\nline2\nEOF```",
     [("bash", "cat > /tmp/f << 'EOF'\nline1\nline2\nEOF", None)]),
    # ── bash: bare-fence form (the one SYSTEM_PROMPT used to show) ──
    ("```\nbash: echo hello\n```",
     [("bash", BASH_CMD, None)]),
    ("```\nbash:echo hello\n```",
     [("bash", BASH_CMD, None)]),
    ("```\nbash: cat > /tmp/f << 'EOF'\nline1\nline2\nEOF\n```",
     [("bash", "cat > /tmp/f << 'EOF'\nline1\nline2\nEOF", None)]),
    # ── mcp: fence-line form ──
    ('```mcp: ticket_create(dept="it", type="bug", priority="high")```',
     [("mcp", "ticket_create", MCP_ARGS)]),
    ("```mcp:ping()```",
     [("mcp", "ping", {})]),
    # ── mcp: bare-fence form (the one SYSTEM_PROMPT used to show) ──
    ('```\nmcp: ticket_create(dept="it", type="bug", priority="high")\n```',
     [("mcp", "ticket_create", MCP_ARGS)]),
    ("```\nmcp:ping()\n```",
     [("mcp", "ping", {})]),
    # ── mixed forms in one turn ──
    ("Sure: ```bash: ls```\nand\n```\nmcp: ping()\n```\ndone",
     [("bash", "ls", None), ("mcp", "ping", {})]),
]

# Item 1: the STANDARD language-tagged fence (```bash\n<cmd>\n```) —
# the form the models emit by default, which the field run (2026-11-06)
# proved the parser dropped: the CEO and four other agents' first turns
# all sat in exactly this shape and parsed to zero actions.
STANDARD_CASES = [
    ("```bash\necho hello\n```",
     [("bash", BASH_CMD, None)]),
    ("```bash\necho hello```",                    # no trailing newline
     [("bash", BASH_CMD, None)]),
    ("```bash   \necho hello\n```",               # trailing spaces on the tag
     [("bash", BASH_CMD, None)]),
    ("```bash\ncat > /tmp/f << 'EOF'\nline1\nline2\nEOF\n```",
     [("bash", "cat > /tmp/f << 'EOF'\nline1\nline2\nEOF", None)]),
    ("```mcp\nticket_create(dept=\"it\", type=\"bug\", priority=\"high\")\n```",
     [("mcp", "ticket_create", MCP_ARGS)]),
    ("```mcp\nping()\n```",
     [("mcp", "ping", {})]),
    # Prose around a standard fence (the field-run turns' shape).
    ("I'll look at the config.\n\n```bash\ncat /path/to/file.txt\n```\n\nDone.",
     [("bash", "cat /path/to/file.txt", None)]),
    # A standard fence that repeats the keyword on its first line must
    # not hand the shell a literal 'bash:' token.
    ("```bash\nbash: echo hello\n```",
     [("bash", BASH_CMD, None)]),
    # The standard form mixed with the legacy forms in one turn.
    ("```bash\nls -la\n```\nand\n```bash: pwd```\nand\n```\nmcp: ping()\n```",
     [("bash", "ls -la", None), ("bash", "pwd", None), ("mcp", "ping", {})]),
]


@pytest.mark.parametrize("text, expected", STANDARD_CASES,
                         ids=[f"std-{i}" for i in range(len(STANDARD_CASES))])
def test_parse_actions_standard_fence(text, expected):
    """Item 1: the standard ```bash/```mcp fence — the form the models
    naturally emit — parses to the right action, exactly like the legacy
    forms."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


# ── I1: tool-call XML (field run 2026-12-13) ────────────────────────
# Qwen-family GGUF models on llama-server serialize tool calls as
# tool_call-style XML even after the PARSE_CORRECTION nudge: the fresh
# company's CEO burned 35 of its 50 turns on parse-warning round-trips
# and died at max-turns with no plan. A well-formed block must parse
# into a real action like any other form.

XML_CASES = [
    # The exact field-run spelling: spaced tag punctuation, the payload
    # un-punctuated before the closer.
    ('< tool_call>\n< function=bash>\n'
     '<parameter=echo "=== x ==="; ls "$HIVE_ROOT/lib"< /parameter>\n'
     '< /function>\n< /tool_call>',
     [("bash", 'echo "=== x ==="; ls "$HIVE_ROOT/lib"', None)]),
    # Punctuated variant — the parameter tag closed with '>' — the
    # trailing bracket is not part of the command.
    ('< tool_call>\n< function=bash>\n<parameter=echo hi>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo hi", None)]),
    # Glued tags, no wrapper, no parameter tag.
    ('< function=bash>\necho plain\n< /function>',
     [("bash", "echo plain", None)]),
    # Missing < /parameter> closer — < /function> ends the payload.
    ('< tool_call>\n< function=bash>\n<parameter=cat x.json\n'
     '< /function>\n< /tool_call>',
     [("bash", "cat x.json", None)]),
    # Multi-line payload (heredoc) up to the closer.
    ('< tool_call>\n< function=bash>\n'
     "<parameter=cat > /tmp/f << 'EOF'\nline1\nline2\nEOF\n"
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "cat > /tmp/f << 'EOF'\nline1\nline2\nEOF", None)]),
    # Two blocks in one turn — both run, in document order.
    ('< tool_call>\n< function=bash>\n<parameter=echo one>\n'
     '< /parameter>\n< /function>\n< /tool_call>\n'
     '< tool_call>\n< function=bash>\n<parameter=echo two>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo one", None), ("bash", "echo two", None)]),
    # Fence + XML in one turn — document order across the forms.
    ('```bash\necho fence\n```\n'
     '< tool_call>\n< function=bash>\n<parameter=echo xml>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo fence", None), ("bash", "echo xml", None)]),
    # MCP-shaped block: key=value payload.
    ('< tool_call>\n< function=ticket_create>\n'
     '<parameter=dept="it", type="bug", priority="high">\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("mcp", "ticket_create", MCP_ARGS)]),
    # MCP-shaped block: JSON-object payload.
    ('< function=chat_send><parameter={"channel": "leadership", '
     '"message": "hi, there"}>< /parameter>< /function>',
     [("mcp", "chat_send",
       {"channel": "leadership", "message": "hi, there"})]),
]


@pytest.mark.parametrize("text, expected", XML_CASES,
                         ids=[f"xml-{i}" for i in range(len(XML_CASES))])
def test_parse_actions_tool_call_xml(text, expected):
    """I1: the tool_call XML block — the serialization Qwen/llama-server
    models emit natively — parses to the right action."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


def test_tool_call_xml_broken_block_is_still_a_near_miss():
    """A block with no closer at all did not parse — it must stay a
    near-miss (the correction path feeds it back), not a silent drop."""
    broken = '< tool_call>\n< function=bash>\n<parameter=echo hi'
    assert HARNESS.parse_actions(broken) == []
    assert HARNESS._near_miss_command_intent(broken) is True
    # The strip leaves it in place (only WELL-FORMED blocks are removed).
    assert HARNESS._strip_tool_call_xml(broken) == broken


def test_strip_tool_call_xml_clears_only_parsed_blocks():
    """The G3 note probe runs on the stripped text: a turn whose blocks
    all parsed must not earn a 'dropped markup' note; malformed markup
    alongside parsed blocks must."""
    good = ('< tool_call>\n< function=bash>\n<parameter=echo one>\n'
            '< /parameter>\n< /function>\n< /tool_call>')
    stripped = HARNESS._strip_tool_call_xml(good)
    assert HARNESS._near_miss_command_intent(stripped) is False
    mixed = good + '\n< tool_call>\n< function=bash>\n<parameter=oops'
    stripped = HARNESS._strip_tool_call_xml(mixed)
    assert HARNESS._near_miss_command_intent(stripped) is True
    assert "oops" in stripped


def test_tool_call_xml_disabled_for_mcp_under_no_mcp():
    """--no-mcp runs parse the bash shape but never an MCP-shaped one
    (the fence mcp forms are disabled the same way)."""
    mcp_text = ('< function=ticket_create>\n<parameter=dept="it">\n'
                '< /parameter>\n< /function>')
    assert HARNESS.parse_actions(mcp_text, no_mcp=True) == []
    assert len(HARNESS.parse_actions(mcp_text)) == 1
    bash_text = ('< tool_call>\n< function=bash>\n<parameter=ls>\n'
                 '< /parameter>\n< /function>\n< /tool_call>')
    assert len(HARNESS.parse_actions(bash_text, no_mcp=True)) == 1


def test_tool_call_xml_inside_closed_fence_belongs_to_the_fence():
    """Fence interiors are masked for the XML scan: markup inside a
    closed fence is the fence parser's business alone (the G2 sentinel
    contract) — the XML parser must not double-parse it into a phantom
    tool call."""
    text = ('```mcp\n< tool_call>\n< function=mcp>\n'
            '< parameter=name value="ticket_create"\n</ tool_call>\n```')
    acts = HARNESS.parse_actions(text)
    assert not [a for a in acts if a["type"] == "mcp"], acts
    assert len([a for a in acts if a["type"] == "mcp-parse-failed"]) == 1


def test_standard_fence_is_not_double_parsed():
    """The three fence regexes are disjoint (they key off what follows
    the opening ```): a single standard block yields exactly one action,
    and a fence-line block never matches the standard regex."""
    assert len(HARNESS.parse_actions("```bash\nls\n```")) == 1
    assert len(HARNESS.parse_actions("```bash: ls```")) == 1
    assert len(HARNESS.parse_actions("```\nbash: ls\n```")) == 1


def test_standard_python_fence_is_not_an_action():
    """Only bash/mcp-tagged standard fences are actions — a ```python
    code sample in prose is not one."""
    text = "Example:\n```python\nprint('hello')\n```\n"
    assert HARNESS.parse_actions(text) == []


def test_mcp_call_inside_bash_block_is_routed_to_mcp():
    """Item 3: the field run's ```bash: mcp__hive__ticket_get(dept="hr",
    ...)``` ran as a shell command and died with '/bin/sh: syntax error
    near unexpected token'. The whole-body mcp__<server>__name(args)
    shape is unambiguous in a bash block and must route to MCP — in every
    fence form."""
    call = 'mcp__hive__ticket_get(dept="hr", ticket_id="HR-0001")'
    for text in (
        f"```bash: {call}```",
        f"```bash\n{call}\n```",
        f"```\nbash: {call}\n```",
    ):
        acts = HARNESS.parse_actions(text)
        assert len(acts) == 1, f"{text!r} -> {acts}"
        assert acts[0]["type"] == "mcp", f"{text!r} -> {acts}"
        assert acts[0]["name"] == "ticket_get", f"{acts[0]['name']}"
        assert acts[0]["args"] == {"dept": "hr", "ticket_id": "HR-0001"}


def test_bash_commands_are_never_misrouted():
    """Item 3 guard: only a whole-body mcp__<server>__name(args) call is
    routed — real bash (multi-command lines, globs, pipelines) stays
    bash."""
    cases = [
        "cd /x && mcp__hive__ticket_get(dept=\"hr\")",   # multi-command line
        "echo mcp__hive__ticket_get()",                  # in an argument
        "ls -la | grep mcp__hive__",                     # in a pipeline
        "mcp__hive__ticket_get(dept=\"hr\") && echo done",  # trailing compound
        "cat $(mcp__hive__ticket_get(dept=\"hr\"))",     # in command subst
    ]
    for cmd in cases:
        acts = HARNESS.parse_actions(f"```bash: {cmd}```")
        assert len(acts) == 1 and acts[0]["type"] == "bash" and \
            acts[0]["command"] == cmd, f"{cmd!r} -> {acts}"


def test_mcp_in_bash_stays_bash_when_mcp_disabled():
    """Item 3: with MCP disabled the call is not routable — it stays a
    bash action (which fails loudly in the shell, as before)."""
    call = 'mcp__hive__ticket_get(dept="hr")'
    acts = HARNESS.parse_actions(f"```bash: {call}```", no_mcp=True)
    assert acts == [{"type": "bash", "command": call}], f"{acts}"


def test_prefixed_tool_names_are_normalized():
    """Item 2: the prompts historically taught mcp__hive__<tool> and
    models still emit it — the parser resolves the prefixed name to the
    plain registered name instead of handing the server an unknown tool.
    (Prompts are de-prefixed in the same change; this is the defense in
    depth for whatever slips through.)"""
    acts = HARNESS.parse_actions(
        '```mcp\nmcp__hive__ticket_get(dept="hr", ticket_id="HR-0001")\n```')
    assert len(acts) == 1, f"{acts}"
    assert acts[0]["type"] == "mcp"
    assert acts[0]["name"] == "ticket_get", f"{acts[0]['name']}"
    assert acts[0]["args"] == {"dept": "hr", "ticket_id": "HR-0001"}

    # Any mcp__<server>__ prefix is stripped, not just the hive one.
    acts = HARNESS.parse_actions('```mcp: mcp__other_server__ping()```')
    assert acts[0]["name"] == "ping", f"{acts[0]['name']}"

    # Plain names pass through unchanged.
    acts = HARNESS.parse_actions("```mcp\nping()\n```")
    assert acts[0]["name"] == "ping"

    # A plain name that merely STARTS with mcp__ (no server__ suffix)
    # is a registered name, not a prefix — leave it alone.
    acts = HARNESS.parse_actions("```mcp\nmcp__x()\n```")
    assert acts[0]["name"] == "mcp__x"



@pytest.mark.parametrize("text, expected", PARSER_CASES,
                         ids=[f"case-{i}" for i in range(len(PARSER_CASES))])
def test_parse_actions_both_forms(text, expected):
    """The prompt's literal example, the fence-line form, and both mcp:
    variants each parse to the right action — exactly one action per
    block, with the documented command / call / args."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


def test_bare_fence_without_keyword_is_not_an_action():
    """A bare fence that does NOT start a line with bash:/mcp: (a code
    sample in prose, a diff) is not an action."""
    text = ("Here is some python:\n```\nprint('hello')\n```\n"
            "And a diff:\n```\n+foo\n```\n")
    assert HARNESS.parse_actions(text) == []


def test_inline_backticks_do_not_match():
    """Single/double inline backticks in prose must not be mistaken for a
    block (the parser keys off triple backticks)."""
    text = "run `bash: cat x` or `mcp: t(a=1)` — or use ``bash: y`` inline."
    assert HARNESS.parse_actions(text) == []


def test_no_mcp_disables_both_mcp_forms():
    text = "```mcp: ping()```\n```\nmcp: ping()\n```\n"
    assert HARNESS.parse_actions(text, no_mcp=True) == []
    assert len(HARNESS.parse_actions(text, no_mcp=False)) == 2


def test_system_prompt_examples_parse():
    """C1 + item 1 guard: every block example in SYSTEM_PROMPT must parse
    to the action the prompt documents. The drift this fixes was exactly
    an unparsed prompt example — an edit that teaches a form the parser
    does not accept must fail here, not in a live company. The prompt
    documents the standard ```bash/```mcp fence FIRST (item 1: the form
    the models emit by default, dropped by the 0.9.0 parser), then the
    two legacy spellings: 5 bash examples + 3 mcp examples = 8."""
    acts = HARNESS.parse_actions(HARNESS.SYSTEM_PROMPT)
    bash_cmds = [a["command"] for a in acts if a["type"] == "bash"]
    mcp_acts = [a for a in acts if a["type"] == "mcp"]

    # The shell example is shown in ALL THREE forms — all must parse.
    assert bash_cmds.count("cat /path/to/file.txt") == 3, (
        f"the shell example does not parse in all three forms: {bash_cmds}"
    )
    # The mcp example is shown in ALL THREE forms — all must parse with
    # the documented args.
    assert len(mcp_acts) == 3, (
        f"the mcp example does not parse in all three forms: {acts}"
    )
    for a in mcp_acts:
        assert a["name"] == "ticket_create", f"{acts}"
        assert a["args"].get("dept") == "backend", f"{a['args']}"
    # The file-read and file-write examples are standard fences.
    assert "cat /path/to/file" in bash_cmds, f"{bash_cmds}"
    assert any(c.startswith("cat > /path/to/file << 'HEREDOC'") and
               "HEREDOC" in c for c in bash_cmds), f"{bash_cmds}"
    # No example may silently vanish: every documented fence block
    # carries an action (8 examples: 5 bash, 3 mcp).
    assert len(acts) == 8, f"expected 8 parseable examples, got {len(acts)}: {acts}"


def test_prompt_lists_standard_form_first():
    """Item 1: SYSTEM_PROMPT presents the STANDARD fence first (the
    preferred form — the one the models emit by default and the 0.9.0
    parser dropped) for both bash and mcp, before the legacy
    keyword-glued and bare-fence spellings."""
    p = HARNESS.SYSTEM_PROMPT
    bash_std = p.index("\n```bash\ncat /path/to/file.txt\n```")
    bash_line = p.index("```bash: cat /path/to/file.txt```")
    bash_bare = p.index("\n```\nbash: cat /path/to/file.txt\n```")
    assert bash_std < bash_line < bash_bare, \
        "bash: standard form must come first, then the legacy forms"
    mcp_call = "ticket_create(dept=\"backend\""
    mcp_std = p.index("\n```mcp\n" + mcp_call)
    mcp_line = p.index("```mcp: " + mcp_call)
    mcp_bare = p.index("\n```\nmcp: " + mcp_call)
    assert mcp_std < mcp_line < mcp_bare, \
        "mcp: standard form must come first, then the legacy forms"


def test_parse_correction_shows_standard_form_first():
    """Item 1: the correction fed back on an unparseable turn must teach
    the standard fence first — the model is most likely to retry in the
    shape it already reached for."""
    p = HARNESS.PARSE_CORRECTION
    assert p.index("```bash\n<your command>\n```") < p.index("```bash: <cmd>```"), \
        "standard form must be listed first in the correction"


# ── G2: quoted values, unparseable fragments, dropped markup ─────────

def test_quoted_comma_value_stays_one_argument():
    """G2: a value containing commas (properly quoted) must not be split
    mid-value — the old plain split cut it and called the tool with
    silently truncated args."""
    acts = HARNESS.parse_actions(
        '```mcp\nticket_move(ticket=IT-9, to=done, '
        'description="fix A, B and C")\n```')
    mcp = [a for a in acts if a["type"] == "mcp"]
    assert len(mcp) == 1, acts
    assert mcp[0]["name"] == "ticket_move"
    assert mcp[0]["args"]["description"] == "fix A, B and C", mcp[0]
    assert mcp[0]["args"]["ticket"] == "IT-9", mcp[0]
    assert not [a for a in acts if a["type"] == "mcp-parse-failed"], acts


def test_quoted_mcp_value_decodes_escape_sequences():
    """M-md (2026-12-14): the model writes a quoted message argument
    containing LITERAL backslash-n pairs (JSON-style escapes in the raw
    fence text). The parser must hand the tool real newlines — the old
    strip-quotes-before-json.loads order could never decode them, and
    chat bodies reached the store as one line of visible backslash-n
    (the dashboard blob report). BS/NL come from chr() so this test
    source carries no ambiguous escape literals."""
    BS, NL = chr(92), chr(10)
    block = NL.join([
        "```mcp",
        'chat_send(channel="dept-legal", '
        'message="first' + BS + 'n' + BS + 'nsecond")',
        "```",
    ])
    acts = HARNESS.parse_actions(block)
    mcp = [a for a in acts if a["type"] == "mcp"]
    assert len(mcp) == 1, acts
    assert mcp[0]["args"]["message"] == "first" + NL + NL + "second", acts
    assert mcp[0]["args"]["channel"] == "dept-legal", acts
    assert not [a for a in acts if a["type"] == "mcp-parse-failed"], acts


def test_quoted_numeric_value_still_parses_to_a_json_scalar():
    """The stripped-first order is preserved: a quoted number still
    arrives as the JSON scalar (int 42), not the raw quoted string."""
    NL = chr(10)
    block = NL.join(["```mcp", 'set_limit(last="42")', "```"])
    acts = HARNESS.parse_actions(block)
    mcp = [a for a in acts if a["type"] == "mcp"]
    assert len(mcp) == 1, acts
    assert mcp[0]["args"]["last"] == 42, mcp[0]


def test_k2_scalar_decodes_quoted_escapes_too():
    """The XML-label path (_k2_scalar) gets the same escape decoding."""
    BS, NL = chr(92), chr(10)
    assert HARNESS._k2_scalar('"a' + BS + 'nb"') == "a" + NL + "b"
    assert HARNESS._k2_scalar("42") == 42
    assert HARNESS._k2_scalar("plain") == "plain"


def test_unparsable_fragment_becomes_a_parse_failure_not_a_call():
    """G2: a fragment that is not key=value means the block did not
    parse — the tool must NOT be called with the truncated prefix; the
    mcp-parse-failed sentinel feeds the model a correction instead."""
    acts = HARNESS.parse_actions(
        "```mcp\nticket_move(foreign garbage, to=done)\n```")
    assert not [a for a in acts if a["type"] == "mcp"], acts
    failed = [a for a in acts if a["type"] == "mcp-parse-failed"]
    assert len(failed) == 1, acts
    assert "foreign garbage" in failed[0]["reason"], failed[0]


def test_xml_markup_inside_mcp_fence_is_a_parse_failure():
    """G2 (field run: FINANCE turns carried < tool_call>-style XML
    inside mcp fences — no tool_name(args) match, and the block
    vanished). It must surface as a parse failure, never disappear."""
    acts = HARNESS.parse_actions(
        '```mcp\n< tool_call>\n< function=mcp>\n'
        '< parameter=name value="ticket_create"\n</ tool_call>\n```')
    assert not [a for a in acts if a["type"] == "mcp"], acts
    failed = [a for a in acts if a["type"] == "mcp-parse-failed"]
    assert len(failed) == 1, acts


def test_empty_mcp_block_is_not_a_parse_failure():
    """An empty ```mcp fence carries no intent — no sentinel, no call."""
    acts = HARNESS.parse_actions("```mcp\n```")
    assert acts == [], acts


# ── J1: field run 2026-12-14 (company #2) — parameter tag written with
# a NAME and the payload on the NEXT line. VP-hr serialized every bash
# call as < function=bash> + < parameter=command> (or < parameter=bash>)
# with the command on the following line; the capture then started with
# a bare 'command>' line, every command died with an sh syntax error
# ('near unexpected token newline') — HR filed ZERO tickets — and the
# stray '>' also tripped the sandbox write-block on plain reads (VP-rd
# x12). A first line that is exactly WORD> can never be valid shell (a
# redirect with no target), so dropping it when real content follows is
# a pure repair; the punctuated single-line variant has no newline
# after CMD> and is untouched.
J1_CASES = [
    ('< tool_call>\n< function=bash>\n< parameter=command>\n'
     'ls -la "$COMPANY_DIR/sprints/" 2>&1 | head -40\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", 'ls -la "$COMPANY_DIR/sprints/" 2>&1 | head -40', None)]),
    ('< tool_call>\n< function=bash>\n< parameter=bash>\n'
     'cat /x/sprints/y-direction.json\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "cat /x/sprints/y-direction.json", None)]),
    # guard: the punctuated single-line variant is untouched
    ('< tool_call>\n< function=bash>\n<parameter=echo hi>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo hi", None)]),
    # guard: a first line that is NOT a bare WORD> is never stripped
    ('< tool_call>\n< function=bash>\n<parameter=echo > hi\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo > hi", None)]),
]


def _check_j_actions(actions, expected, text):
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


@pytest.mark.parametrize("text, expected", J1_CASES,
                         ids=[f"j1-{i}" for i in range(len(J1_CASES))])
def test_parse_actions_j1_parameter_label_line(text, expected):
    _check_j_actions(HARNESS.parse_actions(text), expected, text)


# ── J2: < function=mcp> generic wrapper (field run 2026-12-14) ──────
# VP-rd wrote the transport name as the function and the REAL call in
# the payload; dispatching to a tool literally named 'mcp' burned 14
# turns on 'Unknown tool: mcp'. When the name is the generic 'mcp' and
# the payload is itself a name(args) call, the payload IS the call.

J2_CASES = [
    # vp-rd turn 11 shape: wrapper + full call in the payload.
    ('< tool_call>\n< function=mcp>\n<parameter=ticket_list(dept="rd")\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("mcp", "ticket_list", {"dept": "rd"})]),
    # Punctuated closing bracket after the call, multi-arg payload.
    ('< tool_call>\n< function=mcp>\n'
     '<parameter=ticket_comment(dept="rd", ticket_id="RD-0001", '
     'author="vp-rd", comment="Acc criteria.")>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("mcp", "ticket_comment", {"dept": "rd", "ticket_id": "RD-0001",
                                 "author": "vp-rd",
                                 "comment": "Acc criteria."})]),
    # Guard: a NON-mcp function name is never unwrapped — the payload is
    # still treated as the arg string, exactly as before J2.
    ('< function=ticket_list><parameter=dept="rd">< /parameter>< /function>',
     [("mcp", "ticket_list", {"dept": "rd"})]),
]


@pytest.mark.parametrize("text, expected", J2_CASES,
                         ids=[f"j2-{i}" for i in range(len(J2_CASES))])
def test_parse_actions_j2_mcp_wrapper_unwrap(text, expected):
    """J2: the generic function=mcp wrapper unwraps to the real call."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


# ── J3: tag-punctuation drift + glued names (field run 2026-12-14) ──
# VP-it dropped '=' / '>' from the function tag, glued the tool name
# straight onto the wrapper, and closed some blocks with a bare ``` line:
# 26 parse warnings over 50 turns, died at max-turns.

J3_CASES = [
    # No '=', no '>' — glued straight into the function tag.
    ('< tool_call>\n<functionbash\necho one\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo one", None)]),
    # Colon instead of '>' (fence-line habit bleeding into the tag).
    ('< tool_call>\n<function=bash: echo hi>\n'
     '< /parameter>\n< /function>\n< /tool_call>',
     [("bash", "echo hi", None)]),
    # Glued bare name after the wrapper, closed with a bare ``` line.
    ('< tool_call>bash\ncat /x/ci.yml\n```',
     [("bash", "cat /x/ci.yml", None)]),
    # Glued bare name closed with the XML closer.
    ('< tool_call>bash\necho ok\n< /tool_call>',
     [("bash", "echo ok", None)]),
    # Glued 'mcp>' — the payload is the full call (composes with J2).
    ('< tool_call>mcp>\nticket_comment(dept="it", ticket_id="IT-0001", '
     'author="vp-it", comment="hi")\n< /tool_call>',
     [("mcp", "ticket_comment", {"dept": "it", "ticket_id": "IT-0001",
                                 "author": "vp-it", "comment": "hi"})]),
    # Guard: prose mentioning the wrapper without a closer stays
    # zero-action (the near-miss path still owns it).
    ('I will use < tool_call>bash to run it.',
     []),
]


@pytest.mark.parametrize("text, expected", J3_CASES,
                         ids=[f"j3-{i}" for i in range(len(J3_CASES))])
def test_parse_actions_j3_glued_and_loose_tags(text, expected):
    """J3: glued names and loose tag punctuation parse to real actions."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("command") or a.get("name")) for a in actions]
    want = [(t, n) for t, n, _ in expected]
    assert got == want, f"{text!r} -> {actions}"
    for a, (t, n, args) in zip(actions, expected):
        if t == "mcp":
            assert a["args"] == args, f"{text!r} -> {a}"
        else:
            assert a["command"] == n, f"{text!r} -> {a}"


# ── K2: multi-segment label block under the generic function=mcp wrapper
# (field run 2026-12-14, vp-it ×2 — 'Unknown tool: mcp' twice, and the
# ticket's title/description/work_kind/created_by/source lost to the
# single-segment capture that stopped at the first < /parameter>) ──────

K2_COMPACT = (
    "< tool_call>\n"
    "< function=mcp>\n"
    "< parameter=ping_ticket>\n"
    "dept=it\n"
    "< /parameter>\n"
    "<parameter=type=bug\n"
    "< /parameter>\n"
    "< parameter=priority>\n"
    "high\n"
    "< /parameter>\n"
    "< /function>\n"
    "< /tool_call>"
)

# Verbatim field text — vp-it's spawn-1797223064 stream, event 97. The
# whole 8-argument ticket_create call, exactly as the model serialized
# it (no spaces inside tags, glued '='-values, missing '>' terminators).
K2_FIELD_FIXTURE = """<tool_call>
<function=mcp>
<parameter=ticket_create>
dept=it
</parameter>
<parameter=type=infrastructure
</parameter>
<parameter=priority=critical
</parameter>
<parameter=title>
Stand up Python toolchain with pytest, ruff and bandit wired to the gate contract
</parameter>
<parameter=description>
The repo has no pyproject.toml, requirements.txt or package.json, so nothing installs and nothing runs. Create the Python scaffold (pyproject.toml + tests/ dir + src layout) so hive's gate detection actually fires. Verified against the installed scripts: verification-gates.sh detect_test_cmd keys on pyproject.toml|pytest.ini|setup.cfg and runs `pytest -q --tb=line`; detect_lint_cmd runs `ruff check .`; security-audit.sh prefers bandit then pip-audit. All three binaries are already present on this box (~/.local/bin/{ruff,bandit,pip-audit,pytest}), so the scaffold is the only missing piece. NOTE FOR THE DOER: the CEO direction says strict gates "block the entire sprint" — that is not accurate. A missing framework records tests-pass/lint-pass/security-clean as SKIP, and only FAIL sets GATE_FAIL, so tickets would still reach done. The real cost is different and worse: every code ticket this sprint ships with zero verification signal, and a skip on the dashboard reads like a pass. Do not relax gates.json to compensate; make the gates real instead.
</parameter>
<parameter=work_kind=code
</parameter>
<parameter=created_by=vp-it
</parameter>
<parameter=source=vp-plan
</parameter>
</function>
</tool_call>"""


K2_CASES = [
    # Field spelling: tool name on the first label, bare k=v first body,
    # glued '='-value labels, closing function/tool_call tags.
    (K2_COMPACT,
     [("mcp", "ping_ticket",
       {"dept": "it", "type": "bug", "priority": "high"})]),
    # Prose before the block — the region scan starts at the opener.
    ("Filing the tickets now.\n" + K2_COMPACT,
     [("mcp", "ping_ticket",
       {"dept": "it", "type": "bug", "priority": "high"})]),
    # The J3 glued opener ('< tool_call>mcp>') composes with K2.
    ("< tool_call>mcp>\n"
     "< parameter=ping_ticket>\n"
     "dept=rd\n"
     "< /parameter>\n"
     "< /function>\n"
     "< /tool_call>",
     [("mcp", "ping_ticket", {"dept": "rd"})]),
    # Comma-separated k=v list on the first body.
    ("< function=mcp>\n"
     "< parameter=ping_ticket>dept=it, type=bug\n"
     "< /parameter>\n"
     "< /function>\n"
     "< /tool_call>",
     [("mcp", "ping_ticket", {"dept": "it", "type": "bug"})]),
]


@pytest.mark.parametrize("text, expected", K2_CASES,
                         ids=[f"k2-{i}" for i in range(len(K2_CASES))])
def test_parse_actions_k2_multilabel_mcp_block(text, expected):
    """K2: the generic wrapper's label block rebuilds into the real call."""
    actions = HARNESS.parse_actions(text)
    got = [(a["type"], a.get("name"), a.get("args"))
           for a in actions if a["type"] == "mcp"]
    assert got == expected, f"got {actions!r}"
    assert len(actions) == len(expected)


def test_k2_field_ticket_create_multilabel_block():
    """Verbatim field text: the collapsed mcp(dept=it) call comes back
    whole — every argument the single-segment capture dropped."""
    actions = HARNESS.parse_actions(K2_FIELD_FIXTURE)
    assert len(actions) == 1, actions
    a = actions[0]
    assert a["type"] == "mcp" and a["name"] == "ticket_create", a
    args = a["args"]
    assert args["dept"] == "it"
    assert args["type"] == "infrastructure"
    assert args["priority"] == "critical"
    assert args["work_kind"] == "code"
    assert args["created_by"] == "vp-it"
    assert args["source"] == "vp-plan"
    assert args["title"] == ("Stand up Python toolchain with pytest, ruff "
                             "and bandit wired to the gate contract")
    assert args["description"].startswith("The repo has no pyproject.toml")
    assert args["description"].endswith("make the gates real instead.")


def test_k2_first_label_mcp_is_not_hijacked():
    """The wrapper talking to itself stays the old (failed) path — K2
    only rescues a real tool name in the first label."""
    text = ("< function=mcp>\n< parameter=mcp>\ndepartment=it\n"
            "< /parameter>")
    actions = HARNESS.parse_actions(text)
    assert len(actions) == 1
    assert actions[0]["type"] == "mcp"
    assert actions[0]["name"] == "mcp"          # unchanged fallback
    assert actions[0]["args"] == {"department": "it"}


def test_k2_prose_first_body_falls_back_not_invented():
    """A first body that is not k=v is ambiguous prose — K2 declines and
    the block takes the old path (parse failure); K2 never invents args
    (the G2 philosophy: never call a tool with silently odd arguments)."""
    text = ("< function=mcp>\n< parameter=foo>\nsome prose here\n"
            "< /parameter>\n< parameter=dept>\nrd\n< /parameter>")
    actions = HARNESS.parse_actions(text)
    assert len(actions) == 1
    assert actions[0]["type"] == "mcp-parse-failed", actions


def test_k2_block_is_fully_stripped_for_near_miss():
    """The strip pass mirrors the parse branch: a K2-parsed block leaves
    no markup for the G3 dropped-markup probe (every multi-label block
    earned a parse-warning in the field run)."""
    stripped = HARNESS._strip_tool_call_xml(K2_FIELD_FIXTURE)
    assert "parameter" not in stripped
    assert "ticket_create" not in stripped
    assert not HARNESS._near_miss_command_intent(stripped)
    stripped2 = HARNESS._strip_tool_call_xml(K2_COMPACT)
    assert "ping_ticket" not in stripped2
    assert not HARNESS._near_miss_command_intent(stripped2)
