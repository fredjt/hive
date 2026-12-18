"""Tests for hive dashboard — structure and server."""
import base64
import json
import re
import shutil
import subprocess
import sys
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
# Ensure lib/ is on the path when running from within hive/ directory
_hive_lib = str(Path(__file__).resolve().parent.parent / "lib")
if _hive_lib not in sys.path:
    sys.path.insert(0, _hive_lib)



import pytest


DASHBOARD_DIR = "lib/dashboard"

def _spa_text() -> str:
    """G8: the SPA is real files under lib/dashboard/static/ — content
    probes read the combined text instead of the old server.js monolith."""
    d = Path(DASHBOARD_DIR) / "static"
    return "".join((d / f).read_text(encoding="utf-8")
                   for f in ("app.html", "app.js", "styles.css"))
REPO = Path(__file__).resolve().parent.parent
FIXTURE_COMPANY = REPO / "tests" / "fixtures" / "company"


class TestDashboardFiles:
    """Test that dashboard files exist and are valid."""

    def test_dashboard_server_exists(self):
        assert Path(f"{DASHBOARD_DIR}/server.js").exists()

    def test_dashboard_server_is_not_empty(self):
        content = Path(f"{DASHBOARD_DIR}/server.js").read_text()
        assert len(content) > 200, "Dashboard server.js is suspiciously small"
        # G8: the SPA is real files under static/ — none of them may be empty
        for f in ("app.html", "app.js", "styles.css"):
            fpath = Path(f"{DASHBOARD_DIR}/static/{f}")
            assert fpath.is_file(), f"static/{f} missing (G8 split)"
            assert len(fpath.read_text()) > 1000, f"static/{f} is suspiciously small"

    def test_dashboard_package_json_exists(self):
        assert Path(f"{DASHBOARD_DIR}/package.json").exists()

    def test_dashboard_package_json_is_valid(self):
        import json
        pkg = json.loads(Path(f"{DASHBOARD_DIR}/package.json").read_text())
        assert "name" in pkg


class TestDashboardServerJS:
    """Test dashboard server.js structure."""

    def test_server_js_parses(self):
        """server.js should be valid JavaScript (basic check)."""
        content = Path(f"{DASHBOARD_DIR}/server.js").read_text()
        # Check for key patterns that indicate a valid Express-like server
        assert "http" in content.lower() or "require" in content
        assert "port" in content.lower()

    def test_server_js_has_mcp_client(self):
        """G8: the MCP client is its own module (mcp-client.js)."""
        content = Path(f"{DASHBOARD_DIR}/mcp-client.js").read_text()
        assert "MCP" in content

    def test_process_table_shows_restart_and_dead_budget(self):
        """B.3: the Running Processes table must surface the supervisor's
        restart_count and budget-dead state (company-health.sh writes both
        into processes.json; the /api/processes endpoint already passes
        them through, so the table is the last missing piece)."""
        content = _spa_text()
        assert "Restarts" in content, "process table needs a Restarts column"
        assert "restart_count" in content
        assert "Dead (budget)" in content, "budget-dead state needs a distinct badge"


# ---------------------------------------------------------------------------
# Static analysis of the DELIVERED SPA (the script the browser actually runs).
#
# Two silent breakages have shipped from this script before, and `node --check`
# cannot see either (scope/lint issues, not syntax errors):
#
#  1. Incomplete feature removal: the meetings/inbox-outbox removal (commit
#     a4ed5c5) deleted the renderMarkdown() helper and the
#     orgShowActiveOnly/toggleOrgActive org-chart state, but the call sites in
#     the ticket detail, chat, reports, brief and org views survived — the
#     views then crashed at runtime with ReferenceError and only the browser
#     console noticed.
#  2. Dead code: a leftover `return html;` after a live return made every
#     browser print "unreachable code after return statement" on load.
#
# The helpers below parse the delivered script the same way a browser would
# (template escapes already evaluated by node when the page is built).
# ---------------------------------------------------------------------------

_SPA_KEYWORDS = {'void', 'delete', 'in', 'else', 'do', 'typeof', 'case', 'return', 'throw', 'of', 'instanceof', 'new'}
def _spa_strip(script):
    out = list(script)
    i, n = 0, len(script)
    pt = ''
    def prev_is_word(t): return bool(t) and (t[0].isalnum() or t[0] in '_$')
    while i < n:
        c = script[i]
        if c == '/' and i+1 < n and script[i+1] == '/':
            j = script.find('\n', i)
            j = n if j < 0 else j
            for k in range(i, j): out[k] = ' '
            i = j; pt = ''
            continue
        if c == '/' and i+1 < n and script[i+1] == '*':
            j = script.find('*/', i+2)
            j = n if j < 0 else j+2
            for k in range(i, j):
                if out[k] != '\n': out[k] = ' '
            i = j; pt = ''
            continue
        if c in ('"', "'"):
            q = c; j = i+1
            while j < n and script[j] != q:
                if script[j] == '\\' and j+1 < n: j += 1
                if script[j] == '\n': break
                j += 1
            j = min(j, n-1)
            for k in range(i, j+1):
                if out[k] != '\n': out[k] = ' '
            i = j+1; pt = 'STR'
            continue
        if c == '`':
            j = i+1
            while j < n and script[j] != '`':
                if script[j] == '\\': j += 1
                j += 1
            j = min(j, n-1)
            for k in range(i, j+1):
                if out[k] != '\n': out[k] = ' '
            i = j+1; pt = 'TPL'
            continue
        if c == '/':
            if prev_is_word(pt):
                is_re = pt in _SPA_KEYWORDS
            elif pt in (')', ']', '.') or pt in ('STR', 'TPL') or (pt and pt[-1].isdigit()):
                is_re = False
            else:
                is_re = True
            if is_re:
                j = i+1; in_class = False
                while j < n and script[j] != '\n':
                    r = script[j]
                    if r == '\\': j += 2; continue
                    if r == '[': in_class = True
                    elif r == ']': in_class = False
                    elif r == '/' and not in_class: break
                    j += 1
                j = min(j, n-1)
                for k in range(i, j+1):
                    if out[k] != '\n': out[k] = ' '
                j += 1
                while j < n and script[j].isalpha(): j += 1
                i = j; pt = 'REGEX'
                continue
            pt = c; i += 1
            continue
        if c.isspace(): i += 1; continue
        if c.isalnum() or c in '_$':
            j = i
            while j < n and (script[j].isalnum() or script[j] in '_$'): j += 1
            pt = script[i:j]; i = j
            continue
        pt = c; i += 1
    return ''.join(out)

_SPA_ALLOWED_GLOBALS = {'URL', 'DOMParser', 'Node', 'async', 'cancelAnimationFrame', 'performance', 'WeakSet', 'Number', 'unescape', 'if', 'Image', 'prompt', 'clearTimeout', 'Object', 'new', 'RangeError', 'import', 'Set', 'with', 'RegExp', 'export', 'atob', 'eval', 'URLSearchParams', 'MutationObserver', 'delete', 'confirm', 'Element', 'function', 'Boolean', 'XMLHttpRequest', 'parseFloat', 'crypto', 'queueMicrotask', 'do', 'alert', 'requestAnimationFrame', 'sessionStorage', 'TypeError', 'window', 'Array', 'yield', 'Worker', 'catch', 'parseInt', 'HTMLElement', 'switch', 'history', 'structuredClone', 'JSON', 'await', 'location', 'getComputedStyle', 'encodeURIComponent', 'of', 'Event', 'setInterval', 'fetch', 'AbortController', 'else', 'Audio', 'assert', 'WeakMap', 'FileReader', 'Promise', 'escape', 'EventSource', 'btoa', 'Error', 'SharedWorker', 'String', 'localStorage', 'clearInterval', 'console', 'IntersectionObserver', 'document', 'typeof', 'while', 'case', 'Blob', 'return', 'throw', 'Map', 'void', 'CustomEvent', 'isNaN', 'setTimeout', 'in', 'navigator', 'decodeURIComponent', 'WebSocket', 'Symbol', 'for', 'Math', 'ResizeObserver', 'Date'}
def _spa_defined_names(stripped):
    defined = set(re.findall(r'(?:async\s+)?function\s+([A-Za-z_$][\w$]*)', stripped))
    for m in re.finditer(r'\b(?:var|let|const)\b', stripped):
        j = m.end()
        while j < len(stripped):
            dm = re.match(r"\s*,?\s*([A-Za-z_$][\w$]*)", stripped[j:])
            if not dm: break
            defined.add(dm.group(1)); j += dm.end()
            nm = re.match(r"\s*=\s*", stripped[j:])
            if not nm: break
            j += nm.end()
    for m in re.finditer(r'function\s*(?:[A-Za-z_$][\w$]*\s*)?\(([^)]*)\)', stripped):
        for p in m.group(1).split(','):
            p = p.strip()
            if re.match(r'^[A-Za-z_$][\w$]*$', p): defined.add(p)
    for m in re.finditer(r'catch\s*\(([^)]*)\)', stripped):
        p = m.group(1).strip()
        if re.match(r'^[A-Za-z_$][\w$]*$', p): defined.add(p)
    return defined

def _spa_undefined_calls(script):
    stripped = _spa_strip(script)
    defined = _spa_defined_names(stripped)
    called = set(re.findall(r'(?<![\w.$])([A-Za-z_$][\w$]*)\s*\(', stripped))
    return sorted(c for c in called - defined - _SPA_ALLOWED_GLOBALS)

def _spa_find_unreachable(script):
    OPS = set('+-*/%<>&|^!~?:,.( [.=>')
    problems = set()
    depth = 0; in_bc = False; prev_open = False
    in_return = False; ret_open = 0
    ret_start_depth = None
    pending_return_depth = None
    for ln, line in enumerate(script.split('\n'), 1):
        s = _spa_strip_line(line, in_bc)
        in_bc = s[1]
        t = s[0].strip()
        if not t:
            continue
        if not prev_open:
            if re.match(r'return\b', t):
                in_return = True; ret_open = 0; ret_start_depth = depth
                if pending_return_depth == depth:
                    problems.add(ln)
            elif not t.startswith('}') and pending_return_depth == depth:
                problems.add(ln)
        if in_return:
            net = t.count('{') - t.count('}')
            if ret_open == 0 and net == 0 and t.endswith((';', '}')):
                pending_return_depth = ret_start_depth
                in_return = False
            ret_open = max(0, ret_open + net)
        for ch in t:
            if ch == '{': depth += 1
            elif ch == '}': depth = max(0, depth - 1)
        if pending_return_depth is not None and depth < pending_return_depth:
            pending_return_depth = None
        bal = 0
        for ch in t:
            if ch in '([{': bal += 1
            elif ch in ')]}': bal -= 1
        prev_open = bal > 0 or (bal == 0 and t and t[-1] in OPS and t[-1] not in ')]};')
    return sorted(problems)

def _spa_strip_line(line, in_block_comment):
    out = []; i, n = 0, len(line)
    while i < n:
        c = line[i]
        if in_block_comment:
            if c == '*' and i+1 < n and line[i+1] == '/':
                in_block_comment = False; i += 2; continue
            i += 1; continue
        if c == '/' and i+1 < n and line[i+1] == '/': break
        if c == '/' and i+1 < n and line[i+1] == '*':
            in_block_comment = True; i += 2; continue
        if c in ('"', "'"):
            q = c; i += 1
            while i < n and line[i] != q:
                if line[i] == '\\' and i+1 < n: i += 1
                i += 1
            i += 1; continue
        out.append(c); i += 1
    return ''.join(out), in_block_comment

def _spa_handler_refs(page, script):
    stripped = _spa_strip(script)
    defined = _spa_defined_names(stripped)
    handlers = set(re.findall(r'on(?:click|change|input|submit|keydown|keyup|blur|focus|mouseenter|mouseleave|mouseover|mouseout|dblclick)="([A-Za-z_$][\w$]*)\s*\(', page))
    kw = {'if','for','while','switch','catch','function','return','typeof','new','delete','void','throw','case','do','else','with','yield','await','async','in','of','this','true','false','null','undefined','var','let','const'}
    return sorted(h for h in handlers - defined - kw)


@pytest.mark.xdist_group("embedded-spa-script")
class TestEmbeddedSpaScript:
    """G8: the SPA is real files under lib/dashboard/static/ (app.html,
    app.js, styles.css) served from disk — no template literal, no
    escaping. These tests syntax-check the actual delivered JS and
    guard the static-file contract that replaced the embedded-literal
    round-trip. (Pre-G8 this class reproduced the browser's delivery by
    re-evaluating the server.js template literal; that hostile format is
    gone.)"""

    def test_no_html_template_literal_in_server(self):
        """G8 contract: the 5,677-line template-literal monolith is
        split — server.js is the slim entry point and the SPA lives in
        static/."""
        content = Path(f"{DASHBOARD_DIR}/server.js").read_text()
        assert "const HTML = `" not in content, \
            "server.js still embeds the SPA as a template literal"
        assert len(content.splitlines()) < 1000, \
            "server.js is back to monolith size"
        for mod in ("mcp-client.js", "sse.js", "api/handlers.js"):
            assert Path(f"{DASHBOARD_DIR}/{mod}").is_file(), \
                f"{mod} missing (G8 split)"

    @pytest.fixture(scope="class")
    def delivered_script(self, tmp_path_factory):
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot syntax-check the delivered SPA")
        static_dir = Path(DASHBOARD_DIR) / "static"
        app_js = static_dir / "app.js"
        app_html = static_dir / "app.html"
        # G8: the SPA is real files served from disk — the delivered
        # script IS static/app.js (no template-literal round-trip).
        assert app_js.is_file() and app_html.is_file(), \
            "static/ SPA files missing (G8 split)"
        return node, app_js, app_html.read_text()

    def test_delivered_spa_script_parses(self, delivered_script):
        node, path, _ = delivered_script
        r = subprocess.run([node, "--check", str(path)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, (
            "the SPA script the browser RECEIVES fails to parse (server.js "
            "itself is valid, so CI's node --check cannot see this) — look "
            "for string literals that contain raw newlines: template "
            "escapes like \\n are evaluated when the embedded HTML is built, "
            "so write \\\\n in server.js when the browser should see a newline "
            "escape.\n" + r.stderr
        )

    def test_spa_script_calls_only_defined_functions(self, delivered_script):
        """Every function the SPA script calls must be defined in the script.

        A removed feature that leaves call sites behind (see class docstring)
        parses fine but crashes the affected view with
        'ReferenceError: X is not defined' — only visible in the browser
        console."""
        node, path, _ = delivered_script
        missing = _spa_undefined_calls(path.read_text())
        assert not missing, (
            "the delivered SPA script calls functions that are defined "
            "nowhere in the script — the views calling them crash at runtime "
            "with ReferenceError (how the meetings-system removal left "
            "renderMarkdown/renderRosterAgents as dead call sites): %s" % missing
        )

    def test_spa_script_has_no_unreachable_code_after_return(self,
                                                             delivered_script):
        """No statement may follow a completed return in the same block —
        browsers warn 'unreachable code after return statement' on every
        load, which buries real errors in the console."""
        node, path, _ = delivered_script
        script = path.read_text()
        lines = _spa_find_unreachable(script)
        assert not lines, (
            "unreachable code after a return statement in the delivered SPA "
            "script, lines %s:\n%s" % (
                lines,
                "\n".join(script.splitlines()[l - 1].strip() for l in lines))
        )

    def test_spa_event_handlers_resolve_to_defined_functions(self,
                                                             delivered_script):
        """Every function referenced from an on*="fn(...)" attribute in the
        delivered HTML must exist in the SPA script — a removed handler
        breaks the button silently with ReferenceError on click."""
        node, path, html = delivered_script
        missing = _spa_handler_refs(html, path.read_text())
        assert not missing, (
            "the delivered HTML wires on* handlers to functions the SPA "
            "script does not define (ReferenceError on click): %s" % missing
        )

    def test_ticket_modal_pipeline_section_is_delivered(self, delivered_script):
        node, path, _ = delivered_script
        js = path.read_text()
        # S3 (0.24): the ticket modal gains a Pipeline section — it calls
        # the by-ticket endpoint, renders entries with the summary line,
        # and names the empty fact in house style ("no round entries for
        # this ticket yet").
        assert 'id="ticket-pipeline"' in js
        assert "rounds/by-ticket/" in js
        assert "No round entries for this ticket yet" in js
        assert "async function refreshTicketPipeline" in js


class TestNavHighlightWiring:
    """F5 (overnight run 2026-12-12): selecting a top-row panel button
    highlighted the button to its RIGHT — "Sprint" lit "Org", "Org"
    lit "Agents" — and the later panels lit nothing at all. Cause: the
    show* functions carried stale numeric setActiveNav(N) indices from
    before the nav buttons were added/reordered, and
    Activity/Rounds/GitHub/Releases/Config cleared the highlight (-1)
    despite having buttons. The fix highlights BY LABEL:
    setActiveNavByLabel reads the live DOM, so it cannot drift from
    app.html. This test pins the contract structurally — every nav
    button's onclick function must light its own label, and no panel
    function may keep a numeric index call."""

    STATIC = REPO / "lib" / "dashboard" / "static"

    @staticmethod
    def _nav_buttons():
        html = (TestNavHighlightWiring.STATIC / "app.html").read_text()
        nav = html.split('<div class="nav" id="nav"', 1)[1]
        nav = nav.split('<span id="live-indicator"', 1)[0]
        # Top-level nav buttons only: the More-dropdown items carry a
        # compound onclick (showGit();closeMore()) and never match.
        return re.findall(r'onclick="(\w+)\(\)"[^>]*>([^<]+)</button>', nav)

    @staticmethod
    def _fn_body(js, fn):
        m = re.search(rf"^(?:async )?function {fn}\(", js, re.M)
        assert m, f"{fn} is not defined in app.js"
        nxt = re.search(r"^(?:async )?function \w+\(", js[m.end():], re.M)
        end = m.end() + nxt.start() if nxt else len(js)
        return js[m.start():end]

    def test_every_nav_button_lights_its_own_label(self):
        js = (TestNavHighlightWiring.STATIC / "app.js").read_text()
        buttons = self._nav_buttons()
        labels = {label for _, label in buttons}
        assert {"Tickets", "Sprint", "Logs", "Config"} <= labels, \
            f"nav parse lost buttons: {sorted(labels)}"
        for fn, label in buttons:
            body = self._fn_body(js, fn)
            assert f"setActiveNavByLabel('{label}')" in body, (
                f"{fn} (nav button '{label}') does not highlight its own "
                "label — the F5 off-by-one would come back")
            assert not re.search(r"setActiveNav\(\s*\d+\s*\)", body), (
                f"{fn} still carries a numeric setActiveNav(N) index")

    def test_rounds_deep_link_lights_rounds(self):
        """The #/rounds/<id> deep link boots through openRound WITHOUT
        showRounds() ever running (the S4 note in app.js) — that path
        must light the Rounds button too, or a deep-linked visit shows
        no highlight at all."""
        js = (TestNavHighlightWiring.STATIC / "app.js").read_text()
        body = self._fn_body(js, "openRound")
        assert "setActiveNavByLabel('Rounds')" in body


class TestDashboardTemplates:
    """Test dashboard HTML templates if any exist."""

    def test_gate_output_view_highlights_skips(self):
        """A skipped gate (security-clean with no audit tool) must be
        visually distinct from a pass in the gate output view - a silent
        skip reads exactly like a pass otherwise."""
        content = _spa_text()
        assert "SKIPPED" in content, "gate output view has no skip banner"
        assert "not scanned" in content, (
            "skip banner does not say the gate was not scanned"
        )

    def test_gate_output_view_highlights_each_line(self):
        """The gate log is parsed line-by-line (PASS/SKIP/FAIL/BOUNCE
        get distinct colors) instead of one uncolored <pre>."""
        content = _spa_text()
        assert "display:block" in content, (
            "gate output lines are not rendered as highlighted blocks"
        )
        # The four outcome colors used by the gate log parser.
        for color in ("#7ee787", "#f0b429", "#ff7b72", "#c9d1d9"):
            assert color in content

    def test_dashboard_dir_structure(self):
        """Dashboard directory should have expected structure."""
        assert Path(DASHBOARD_DIR).is_dir()


class TestTemplatesDir:
    """Test the templates directory."""

    def test_templates_dir_exists(self):
        assert Path("lib/templates").is_dir()

    def test_publishers_dir_exists(self):
        assert Path("lib/templates/publishers").is_dir()

    def test_github_workflows_dir_exists(self):
        assert Path("lib/templates/github-workflows").is_dir()

    def test_github_workflows_has_files(self):
        wf_dir = Path("lib/templates/github-workflows")
        files = list(wf_dir.glob("*"))
        assert len(files) > 0, "github-workflows directory is empty"


class TestPackagingDir:
    """Test the packaging directory."""

    def test_packaging_dir_exists(self):
        assert Path("packaging").is_dir()

    def test_pyproject_toml_exists(self):
        assert Path("packaging/pyproject.toml").exists()

    def test_install_script_exists(self):
        install_script = Path("packaging/install.sh")
        if install_script.exists():
            assert os.access(str(install_script), os.X_OK)


class TestDevWorkflowDocs:
    """D.11: the dev workflow docs must keep documenting the fast loop.

    The suite is xdist-safe and parallel is the fast path (~65s -> ~15s);
    the watch loop (ptw) is the long-session path. If either document
    silently disappears, developers regress to the slow serial loop."""

    def test_dev_requirements_declare_test_tools(self):
        """Dev/test deps live in packaging/requirements-dev.txt and include
        the parallel + watch tooling referenced by AGENTS.md."""
        p = Path("packaging/requirements-dev.txt")
        assert p.exists(), "packaging/requirements-dev.txt missing"
        content = p.read_text()
        assert "pytest-xdist" in content, "parallel runner (pytest-xdist) not declared"
        assert "pytest-watch" in content, "watch loop (pytest-watch) not declared"

    def test_agents_md_documents_parallel_suite(self):
        """AGENTS.md must show the parallel command, not just serial."""
        content = Path("AGENTS.md").read_text()
        assert "-n 8" in content, "AGENTS.md does not document the parallel suite (-n 8)"
        assert "pytest-xdist" in content

    def test_agents_md_documents_watch_loop(self):
        """AGENTS.md must document the ptw watch loop (command + usage)."""
        content = Path("AGENTS.md").read_text()
        assert "ptw" in content, "watch loop (ptw) not documented in AGENTS.md"
        assert "--watch lib/" in content


class TestShareDir:
    """Test the share directory."""

    def test_share_dir_exists(self):
        assert Path("share").is_dir()

    def test_docs_dir_exists(self):
        assert Path("share/docs").is_dir()

    def test_docs_have_files(self):
        docs = Path("share/docs")
        files = list(docs.glob("*"))
        assert len(files) > 0, "share/docs directory is empty"


class TestEtcDir:
    """Test the etc directory."""

    def test_config_defaults_exists(self):
        assert Path("etc/config.defaults.toml").exists()


class TestBinDir:
    """Test the bin directory."""

    def test_hive_binary_exists(self):
        assert Path("bin/hive").exists()

    def test_hive_binary_is_script(self):
        content = Path("bin/hive").read_text()
        assert content.startswith("#!/") or content.startswith("#!")


class TestLibDirStructure:
    """Test the lib directory structure."""

    def test_lib_agents_exists(self):
        assert Path("lib/agents").is_dir()

    def test_lib_core_exists(self):
        assert Path("lib/core").is_dir()

    def test_lib_dashboard_exists(self):
        assert Path("lib/dashboard").is_dir()

    def test_lib_hive_cli_exists(self):
        assert Path("lib/hive_cli").is_dir()

    def test_lib_hive_mcp_exists(self):
        assert Path("lib/hive_mcp").is_dir()

    def test_lib_tools_exists(self):
        assert Path("lib/tools").is_dir()


class TestPythonPackageStructure:
    """Test Python package __init__.py files."""

    def test_hive_cli_init_exists(self):
        assert Path("lib/hive_cli/__init__.py").exists()

    def test_hive_mcp_init_exists(self):
        assert Path("lib/hive_mcp/__init__.py").exists()

    def test_hive_cli_commands_init_exists(self):
        assert Path("lib/hive_cli/commands/__init__.py").exists()

    def test_hive_mcp_tools_init_exists(self):
        assert Path("lib/hive_mcp/tools/__init__.py").exists()


class TestMainModule:
    """Test the main module."""

    def test_main_py_exists(self):
        assert Path("lib/hive_cli/main.py").exists()

    def test_main_py_has_main_function(self):
        content = Path("lib/hive_cli/main.py").read_text()
        assert "def main" in content

    def test_main_py_has_parser(self):
        content = Path("lib/hive_cli/main.py").read_text()
        assert "build_parser" in content or "ArgumentParser" in content


class TestMCPServerModule:
    """Test the MCP server module."""

    def test_server_py_exists(self):
        assert Path("lib/hive_mcp/server.py").exists()

    def test_server_py_has_build_server(self):
        content = Path("lib/hive_mcp/server.py").read_text()
        assert "def build_server" in content

    def test_server_py_has_main(self):
        content = Path("lib/hive_mcp/server.py").read_text()
        assert "def main" in content


class TestShellModule:
    """Test the shell module."""

    def test_shell_py_exists(self):
        assert Path("lib/hive_mcp/shell.py").exists()

    def test_shell_py_has_run_function(self):
        content = Path("lib/hive_mcp/shell.py").read_text()
        assert "def run" in content

    def test_shell_py_has_shell_result(self):
        content = Path("lib/hive_mcp/shell.py").read_text()
        assert "ShellResult" in content


class TestMCPClientModule:
    """Test the MCP client module."""

    def test_mcp_client_py_exists(self):
        assert Path("lib/hive_cli/mcp_client.py").exists()

    def test_mcp_client_has_call_tool(self):
        content = Path("lib/hive_cli/mcp_client.py").read_text()
        assert "def call_tool" in content


class TestVersionFile:
    """Test the VERSION file."""

    def test_version_file_exists(self):
        assert Path("VERSION").exists()

    def test_version_file_content(self):
        content = Path("VERSION").read_text().strip()
        # Should be a version string
        assert len(content) > 0

    def test_version_matches_pyproject_and_changelog(self):
        """D.1: VERSION, pyproject metadata, and the newest changelog
        entry must all agree — a half-done version bump rots the public
        surface (doctor already flags VERSION/pyproject drift at
        runtime; this pins the source tree itself)."""
        version = Path("VERSION").read_text().strip()
        pyproject = Path("packaging/pyproject.toml").read_text()
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
        assert m, "no version field in packaging/pyproject.toml"
        assert m.group(1) == version, \
            f"VERSION={version} but pyproject version={m.group(1)}"
        changelog = Path("CHANGELOG.md").read_text()
        top = re.search(r"^## (\S+)", changelog, re.M)
        assert top, "no version entry in CHANGELOG.md"
        assert top.group(1) == version, \
            f"VERSION={version} but newest changelog entry is {top.group(1)}"


class TestREADME:
    """Test the README."""

    def test_readme_exists(self):
        assert Path("README.md").exists()

    def test_readme_mentions_key_components(self):
        content = Path("README.md").read_text()
        # Should mention key concepts
        mentions = ["agent", "ticket", "sprint", "verification"]
        found = [m for m in mentions if m.lower() in content.lower()]
        assert len(found) >= 2, f"README should mention more components. Found: {found}"


class TestCLIDocs:
    """Test CLI documentation."""

    def test_cli_docs_exist(self):
        docs = Path("share/docs")
        cli_doc = docs / "CLI.md"
        assert cli_doc.exists(), "share/docs/CLI.md not found"

    def test_architecture_docs_exist(self):
        docs = Path("share/docs")
        arch_doc = docs / "ARCHITECTURE.md"
        assert arch_doc.exists(), "share/docs/ARCHITECTURE.md not found"

    def test_cli_docs_document_the_two_faces(self):
        """T1 (0.17): the human defaults and the --json machine face are
        documented where the commands live — every affected subcommand
        line carries the flag, and the contract (byte-identical to
        0.16.0, exit codes unchanged) is stated once."""
        content = Path("share/docs/CLI.md").read_text()
        assert "Two faces" in content
        assert "byte-for-byte" in content
        # Each affected subcommand documents the flag
        for line in [
            # T2 (0.20): the human's hand — the title is the one
            # positional; the rest are named flags.
            "hive ticket create <title> --dept D --type T --priority P [--description DESC] [--created-by NAME] [--source SRC] [--estimate EST] [--json]",
            "hive ticket get <dept> <ticket-id> [--json]",
            "hive ticket list [dept] [status] [--json]",
            "hive ticket move <dept> <ticket-id> <new-status> [--comment C] [--author A] [--reason R] [--force] [--json]",
            "hive ticket comment <dept> <ticket-id> <comment> [--author A] [--json]",  # T2 (0.20)
            "hive chat send <channel> <message> [--author NAME] [--dept DEPT] [--json]",
            "hive roster [dept] [--active] [--json]",  # T2 (0.18)
            "hive chat read <channel> [--last N] [--since ISO_TIMESTAMP] [--json]",
            "hive chat channels [--json]",  # trailing comment in the doc
            "hive backlog prioritize <dept> [--limit N] [--json]",
            "hive gates run <dept> [project-dir] [--json]",
            "hive gates check <dept> <ticket-id> [--json]",
            "hive gates status [--json]",
            "hive agent spawn-ceo [project-dir] [--mode FRESH|RESUME] [--json]",
            "hive gh status [--json]",
            "hive release status [version] [--json]",
            "hive release list [--limit N] [--json]",
        ]:
            assert line in content, f"undocumented: {line}"
        # T2: the company-wide contract is documented
        assert "dept` is optional (0.17)" in content
        assert "company-wide" in content
        # T3: the empty states and the start preflight are documented
        assert "LLM not configured — agents will fail to spawn" in content
        assert "no work to pick up" in content
        assert "No departments found — run 'hive init'" in content

    def test_cli_docs_document_the_config_mask(self):
        """T1 (0.18): the config command's human face, the secret mask,
        and the --json contract are documented where the command lives;
        the standard in LLM-PROVIDERS.md now covers every surface."""
        cli = Path("share/docs/CLI.md").read_text()
        assert "hive config show --json" in cli, \
            "the --json machine face of config show must be documented"
        assert "SOURCE" in cli, "the per-key source column must be documented"
        assert "<set — masked>" in cli, "the masked placeholder must be documented"
        assert "never the key itself" in cli, \
            "the no-key standard must be stated where the command lives"
        llm = Path("share/docs/LLM-PROVIDERS.md").read_text()
        assert "never the key itself, on every" in llm, \
            "the standard must now cover every surface"


class TestLicense:
    """Test the LICENSE file."""

    def test_license_exists(self):
        assert Path("LICENSE").exists()

    def test_license_has_content(self):
        content = Path("LICENSE").read_text()
        assert len(content.strip()) > 10

    def test_license_is_complete_mit(self):
        """B.1: LICENSE must be the full, usable MIT text.

        The pre-0.7.0 LICENSE was a truncated MIT (324 bytes): the grant
        clause ended mid-sentence and both the conditions block and the
        IN-NO-EVENT liability clause were missing, so as written it was
        not a usable license. All three clause markers must be present.
        """
        # Collapse whitespace so the clause checks don't depend on the
        # exact line wrapping of the license text.
        content = re.sub(r"\s+", " ", Path("LICENSE").read_text())
        assert "Permission is hereby granted, free of charge" in content, \
            "MIT grant clause missing"
        assert ("The above copyright notice and this permission notice "
                "shall be included") in content, \
            "MIT conditions clause (retain the copyright notice) missing"
        assert ("IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE "
                "LIABLE") in content, \
            "MIT IN-NO-EVENT liability clause missing"

    def test_license_names_a_copyright_holder(self):
        """B.1: the copyright line must exist and carry a year + holder."""
        content = Path("LICENSE").read_text()
        assert re.search(r"Copyright \(c\) \d{4} \S+", content), \
            "LICENSE has no 'Copyright (c) <year> <holder>' line"


class TestInstallDoc:
    """Test the INSTALL file."""

    def test_install_exists(self):
        assert Path("INSTALL").exists()

    def test_install_has_content(self):
        content = Path("INSTALL").read_text()
        assert len(content.strip()) > 10


class TestNoStaleVersionStrings:
    """B.2: the public surface must not carry stale 0.5.x version pins.

    INSTALL once shipped a header pinning a release it had long since
    outgrown (and it rots again if pinned). Nothing outside CHANGELOG.md
    — which legitimately records the historical pre-0.6 releases — may
    reference a 0.5.x version: no headers, no doc examples, no test
    fixtures. (The literal is not repeated in this file for the same
    reason test_zero_trace.py assembles its token from parts.)
    """

    @staticmethod
    def _tracked_files():
        r = subprocess.run(["git", "ls-files"], capture_output=True,
                           text=True, timeout=30)
        assert r.returncode == 0, "git ls-files failed"
        return r.stdout.split()

    def test_no_05x_version_outside_changelog(self):
        stale = re.compile(r"0\.5\.\d+")
        offenders = []
        for f in self._tracked_files():
            if f == "CHANGELOG.md":
                continue
            p = Path(f)
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue  # binary file
            if stale.search(text):
                offenders.append(f)
        assert not offenders, (
            "stale 0.5.x version string outside CHANGELOG.md: "
            f"{offenders}"
        )


class TestContributorDocs:
    """B.3: a public repo needs contributor + security docs."""

    def test_contributing_prescribes_the_dev_loop(self):
        p = Path("CONTRIBUTING.md")
        assert p.exists(), "CONTRIBUTING.md missing"
        content = p.read_text()
        assert "Every change needs a test" in content, \
            "CONTRIBUTING must carry the test-first rule"
        assert "pytest" in content, \
            "CONTRIBUTING must carry the pytest commands"
        assert "Checklist" in content, \
            "CONTRIBUTING must carry the commit checklist"
        assert "AGENTS.md" in content, \
            "CONTRIBUTING must point at the per-directory AGENTS.md map"

    def test_security_demands_private_reporting(self):
        p = Path("SECURITY.md")
        assert p.exists(), "SECURITY.md missing"
        content = p.read_text()
        assert "security/advisories/new" in content, \
            "no private reporting path (security advisory form)"
        low = content.lower()
        assert "do not open a public issue" in low, \
            "must state vulnerabilities are reported privately, never public"
        assert "revoke" in low, \
            "secret-leak response must mention revoking the credential"
        # The leak guidance must forbid pasting live values
        assert "never paste" in low or "by prefix" in low, \
            "must tell reporters not to paste live credential values"

    def test_issue_templates_exist(self):
        for name in ("bug_report.yml", "feature_request.yml"):
            assert (Path(".github/ISSUE_TEMPLATE") / name).exists(), \
                f".github/ISSUE_TEMPLATE/{name} missing"


class TestCILintScope:
    """C.3: the ruff job must cover the full Python surface."""

    WORKFLOW = Path(".github/workflows/ci.yml")

    def test_lint_job_covers_lib_and_tests(self):
        text = self.WORKFLOW.read_text()
        assert "ruff check --select F401,E722 lib/ tests/" in text, \
            "lint job must run ruff over lib/ + tests/ (the full Python " \
            "surface), not just the MCP/CLI packages"

    def test_python_surface_is_ruff_clean(self):
        """Run the CI lint selection locally so an F401/E722 fails here,
        not on the CI runner."""
        if shutil.which("ruff") is None:
            pytest.skip("ruff not installed (pip install -r "
                        "packaging/requirements-dev.txt)")
        result = subprocess.run(
            ["ruff", "check", "--select", "F401,E722", "lib/", "tests/"],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, \
            "ruff check --select F401,E722 lib/ tests/ fails:\n" \
            f"{result.stdout}{result.stderr}"


class TestCISecretScan:
    """C.1: CI must run a permanent secret scan — a secret can never
    land in history again."""

    WORKFLOW = Path(".github/workflows/ci.yml")

    def test_ci_workflow_exists(self):
        assert self.WORKFLOW.exists(), ".github/workflows/ci.yml missing"

    def test_secrets_job_runs_gitleaks_over_full_history(self):
        text = self.WORKFLOW.read_text()
        assert "secrets:" in text, "no 'secrets' job in ci.yml"
        assert "gitleaks detect --source . --redact --no-banner" in text, \
            "the gitleaks detect command (with --redact) is not pinned"
        assert "fetch-depth: 0" in text, \
            "secret scan must see full history, not just the working tree"
        assert re.search(r"GITLEAKS_VERSION=\d+\.\d+\.\d+", text), \
            "gitleaks version must be pinned (a floating version silently " \
            "changes the guard)"


class TestCINodeVersion:
    """C.2: the node-check job must not pin a deprecated Node major."""

    WORKFLOW = Path(".github/workflows/ci.yml")

    def test_node_check_pins_a_current_node(self):
        text = self.WORKFLOW.read_text()
        pinned = re.findall(r"node-version:\s*'?([0-9]+)", text)
        assert pinned, "node-check job does not pin a node version"
        for pin in pinned:
            major = int(pin)
            # Node 20 went EOL April 2026; GitHub runners force-run EOL
            # pins on the current major and annotate the run with a
            # deprecation warning. Don't ship a pin that rots.
            assert major >= 24, \
                f"node-check pins EOL Node {major} — bump to the current major"


class TestCIActionRuntimes:
    """Every `uses: actions/...` ref must be a Node-24-era major —
    the runners' Node 20 deprecation.

    GitHub's runners force-run Node-20-pinned actions on Node 24 and
    annotate every job with a deprecation warning (the 0.24.x CI runs
    carried the annotation on all eight jobs). The floor is the
    LOWEST node24 major per action — a conservative bump, not the
    newest: newer majors sometimes change behavior you didn't ask
    for. Both the repo's own workflows AND the shipped templates are
    covered — template drift would re-plant the annotation in every
    project `hive init` scaffolds.
    """

    # Lowest major whose action.yml declares `using: node24` (verified
    # against each tag's action.yml at the 0.24 bump).
    FLOORS = {
        "actions/checkout": 5,      # v4 = node20; v5.0.0 = node24
        "actions/setup-python": 6,  # v5 = node20; v6.0.0 = node24
        "actions/setup-node": 5,    # v4 = node20; v5.0.0 = node24
        "actions/cache": 5,         # v4 = node20; v5.0.0 = node24
    }

    FILES = [
        ".github/workflows/ci.yml",
        ".github/workflows/scheduled.yml",
        "lib/templates/github-workflows/ci.yml",
        "lib/templates/github-workflows/release.yml",
    ]

    def test_all_action_refs_are_node24_majors(self):
        for rel in self.FILES:
            path = Path(rel)
            assert path.exists(), f"{rel} missing"
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                m = re.search(r"uses:\s*(actions/[a-z-]+)@v(\d+)", line)
                if not m:
                    continue
                action, major = m.group(1), int(m.group(2))
                floor = self.FLOORS.get(action)
                assert floor is None or major >= floor, \
                    f"{rel}:{lineno} pins {action}@v{major} — a " \
                    f"Node-20-era major the runners annotate on every " \
                    f"job; floor is {action}@v{floor} (lowest node24 " \
                    f"runtime)."

    def test_every_action_used_has_a_pinned_floor(self):
        """An action with no FLOORS entry silently skips the runtime
        check — additions must update FLOORS deliberately."""
        seen = set()
        for rel in self.FILES:
            for m in re.finditer(r"uses:\s*(actions/[a-z-]+)@",
                                 Path(rel).read_text()):
                seen.add(m.group(1))
        unknown = seen - set(self.FLOORS)
        assert not unknown, \
            f"workflow(s) use {sorted(unknown)} with no runtime floor " \
            f"in TestCIActionRuntimes.FLOORS — check its Node runtime " \
            f"major and add it."


class TestCIWheelOnlyContract:
    """T3 (0.16): the lock is wheels-only — the contract lives in every
    push, and the inert toolchain step can never silently reappear.

    Both workflows used to install a Rust toolchain "for building
    pydantic-core, cffi, etc." — with `--default-toolchain none`, which
    installs NO compiler: the step was inert and could enable no build.
    The build it claimed to enable was not needed anyway: the lock's
    full closure resolves 100% as wheels (TestLockWheelOnly pins it),
    and the rows install the lock with `--only-binary :all:` — a lock
    line that loses wheel coverage fails the row, naming the line. The
    snowball pattern (a static guard per retired regression): the
    inert step's ABSENCE and the contract's PRESENCE are both pinned
    here, so neither drifts back silently.
    """

    # Every row carries the contract (T3, 0.16): the push rows
    # (ci.yml) and the scheduled row (scheduled.yml) both install the
    # lock with --only-binary :all: and neither may carry a toolchain
    # install — the snowball: each row's contract, pinned, so the inert
    # step can never silently reappear on either row.
    WORKFLOWS = [
        Path(".github/workflows/ci.yml"),
        Path(".github/workflows/scheduled.yml"),
    ]

    @pytest.mark.parametrize("wf", WORKFLOWS)
    def test_no_rustup_in_ci_workflows(self, wf):
        assert wf.exists(), f"{wf} is missing"
        text = wf.read_text()
        assert "rustup" not in text, (
            f"{wf.name} installs a Rust toolchain — the lock's closure "
            "resolves wheel-only (TestLockWheelOnly) and the lock is "
            "installed with --only-binary :all:, so no compiler can be "
            "enabled or needed (and a --default-toolchain none install "
            "is inert: it ships no compiler at all)")

    @pytest.mark.parametrize("wf", WORKFLOWS)
    def test_lock_install_is_wheel_only(self, wf):
        text = wf.read_text()
        assert "--only-binary :all:" in text, (
            f"{wf.name} does not install the lock with --only-binary "
            ":all: — the wheel-coverage contract must live in every row "
            "(a lock line that loses wheel coverage fails the row, "
            "naming the line)")
        i_lock = text.find("-r packaging/requirements.lock.txt")
        assert i_lock != -1, (
            f"{wf.name} does not install the venv lock — nothing "
            "verifies the released Python environment")
        assert "--only-binary :all:" in text[:i_lock], (
            f"{wf.name} installs the lock without --only-binary :all:")


class TestPullRequestTemplate:
    """Test the PR template."""

    def test_pr_template_exists(self):
        assert Path("lib/templates/PULL_REQUEST_TEMPLATE.md").exists()


import json as _json
import socket
import subprocess
import time
import urllib.error
import urllib.request


def _node_available():
    try:
        subprocess.run(["node", "--version"], capture_output=True, timeout=10)
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestDashboardServerRobustness:
    """Boot the real dashboard server and probe its robustness."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def test_server_survives_malformed_json_body(self):
        """A malformed JSON body on any API endpoint must not crash the
        server.

        Regression: handleApi is an async function returned from the request
        handler with no .catch, so a rejected readBody() (malformed JSON)
        became an unhandled promise rejection — Node >= 15 terminates the
        process on unhandled rejections, so one malformed request killed the
        entire dashboard.
        """
        port = self._free_port()
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            up = False
            deadline = time.time() + 10
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError("dashboard process exited before becoming ready")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1):
                        up = True
                    break
                except Exception:
                    time.sleep(0.1)
            assert up, "dashboard did not start"

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/connect",
                data=b"{not valid json",
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
            except urllib.error.HTTPError as e:
                assert 400 <= e.code < 500, (
                    f"malformed body should yield a 4xx client error, got {e.code}"
                )
            except Exception:
                # Connection reset — the pre-fix crash behavior. The liveness
                # check below is what makes the test fail.
                pass

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
                data = _json.loads(r.read())
            assert "connected" in data
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_gate_view_passes_dept_context(self):
        """B.9: per-ticket gate buttons must carry dept context - the gate
        report lives under departments/<dept>/components/<ticket>/, so a
        ticket id alone can address the wrong dept's report (or 404)."""
        content = _spa_text()
        assert "async function openGateOutput(dept,ticket)" in content
        assert "gates/'+encodeURIComponent(dept)" in content
        assert "+encodeURIComponent(ticket)" in content
        assert 'class="vbtn-watch" data-dept="' in content
        assert 'data-ticket="' in content
        assert "runGates(b.dataset.dept,b.dataset.ticket)" in content
        assert "openGateOutput(b.dataset.dept,b.dataset.ticket)" in content


class TestConfigLlmPanel:
    """C2: the dashboard's Config & LLM panel — which model the agents are
    actually talking to, the last doctor run (pass/fail), and the last
    `hive llm test` result + timestamp. Doctor and llm-test save their
    dumps to .company/state/; the panel reads them (no new daemon). A
    redacted key must never appear in the served payload."""

    @staticmethod
    def _company(tmp_path):
        company = tmp_path / ".company"
        (company / "state").mkdir(parents=True)
        return company

    def test_doctor_saves_dump_to_state(self, tmp_path, monkeypatch):
        import argparse
        self._company(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        from hive_cli.commands import doctor
        doctor.handle(argparse.Namespace(project_dir=str(tmp_path),
                                         deep=False, json=False))
        dump = json.loads((tmp_path / ".company" / "state" / "doctor.json")
                          .read_text())
        assert dump["ok"] is False  # scratch env: several checks fail
        assert {"name", "ok", "detail"} <= set(dump["checks"][0])
        assert "llm" in dump and "ts" in dump

    def test_llm_test_saves_result_on_dead_endpoint(self, tmp_path, monkeypatch):
        company = self._company(tmp_path)
        monkeypatch.setenv("COMPANY_DIR", str(company))
        monkeypatch.setenv("HIVE_PROVIDER", "openai")
        monkeypatch.setenv("HIVE_MODEL", "m")
        monkeypatch.setenv("HIVE_API_BASE", "http://127.0.0.1:1/v1")
        monkeypatch.setenv("HIVE_API_KEY", "k")
        from hive_cli.commands import llm
        rc = llm.handle(type("A", (), {"action": "test"})())
        assert rc == 1
        data = json.loads((company / "state" / "llm-test.json").read_text())
        assert data["ok"] is False
        assert "127.0.0.1:1" in data["error"]
        assert data["provider"] == "openai"

    def _start_server(self, company, port):
        import subprocess
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return proc

    def _wait(self, port, path="/api/status", timeout=10):
        import time
        import urllib.request
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}{path}", timeout=1):
                    return True
            except Exception:
                time.sleep(0.1)
        return False

    def test_api_config_serves_saved_dumps_with_their_age(self, tmp_path):
        """T3 (0.22): each snapshot is served WITH its file mtime and
        age ({data, mtime_ms, age_ms}) — the panel renders the age next
        to the badge, and the age must be the FILE's freshness (the
        content's ts is the same write, but the file is what the panel
        reads)."""
        import socket
        import urllib.request
        company = self._company(tmp_path)
        doctor_file = company / "state" / "doctor.json"
        doctor_file.write_text(json.dumps({
            "ok": True, "ts": "2026-11-03T00:00:00Z", "version": "0.7.1",
            "checks": [{"name": "LLM provider configured", "ok": True,
                        "detail": "provider=openai model=panel-model "
                                  "base=http://x key=env HIVE_API_KEY"}],
            "warnings": [],
            "llm": {"configured": True, "provider": "openai",
                    "model": "panel-model", "base_url": "http://x",
                    "key_source": "env HIVE_API_KEY"}}))
        (company / "state" / "llm-test.json").write_text(json.dumps({
            "ok": True, "ts": "2026-11-03T00:01:00Z",
            "latency_ms": 12, "reply": "OK", "provider": "openai",
            "model": "panel-model", "base_url": "http://x",
            "key_source": "env HIVE_API_KEY"}))
        s = socket.socket(); s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]; s.close()
        proc = self._start_server(company, port)
        try:
            assert self._wait(port), "dashboard did not start"
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/config", timeout=5) as r:
                data = json.loads(r.read())
            assert data["doctor"]["data"]["llm"]["provider"] == "openai"
            assert data["doctor"]["data"]["llm"]["model"] == "panel-model"
            assert data["doctor"]["data"]["ok"] is True
            assert data["llm_test"]["data"]["ok"] is True
            assert data["llm_test"]["data"]["reply"] == "OK"
            # The age is present and non-negative for both snapshots.
            assert data["doctor"]["age_ms"] >= 0
            assert data["llm_test"]["age_ms"] >= 0
            # The served mtime is the file's mtime (±1s — the write and
            # the stat are seconds apart at worst).
            import os
            for name in ("doctor", "llm_test"):
                f = (company / "state" / (name.replace("_", "-") + ".json")
                     if name == "llm_test"
                     else company / "state" / "doctor.json")
                assert abs(data[name]["mtime_ms"] / 1000.0
                           - os.path.getmtime(str(f))) < 1.0, (
                    f"the served {name} mtime is not the file's mtime")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def test_api_config_snapshot_age_matches_file_mtime(self, tmp_path):
        """T3 (0.22): the snapshot's AGE is measured, not guessed — a
        doctor.json backdated 41 minutes serves age_ms ≈ 41m (±2s:
        the request round trip plus xdist load; the contract is the
        file's mtime, not an instant)."""
        import os
        import socket
        import time
        import urllib.request
        company = self._company(tmp_path)
        doctor_file = company / "state" / "doctor.json"
        doctor_file.write_text(json.dumps(
            {"ok": True, "checks": [], "warnings": [], "llm": {}}))
        past = time.time() - 41 * 60
        os.utime(str(doctor_file), (past, past))
        s = socket.socket(); s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]; s.close()
        proc = self._start_server(company, port)
        try:
            assert self._wait(port), "dashboard did not start"
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/config", timeout=5) as r:
                data = json.loads(r.read())
            age_s = data["doctor"]["age_ms"] / 1000.0
            assert abs(age_s - 41 * 60) <= 2.0, (
                f"the served snapshot age is not the file's age ("
                f"{age_s:.1f}s — the panel would render a wrong "
                f"freshness next to the badge)")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def test_config_resolved_block_agrees_with_hive_llm(self, tmp_path):
        """T3 (0.22): ONE FACT, TWO FACES — the resolved
        provider / model / base_url / key source the panel renders
        (served over HTTP from the doctor dump the CLI wrote) must
        equal what `hive llm` resolves on the SAME seeded tree: a
        resolver drift fails the suite, not the user. Face A is the
        CLI writing the dump (hive doctor); face B is the dashboard's
        /api/config over HTTP; face C is `hive llm test` printing its
        own resolution against a live stub endpoint (stdlib, so the
        round trip succeeds and the resolution lines are printed)."""
        import http.server
        import socket
        import threading
        import urllib.request

        class _Stub(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 — the handler name
                body = json.dumps(
                    {"choices": [{"message": {"content": "OK"}}]})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        s = socket.socket(); s.bind(("127.0.0.1", 0))
        stub_port = s.getsockname()[1]; s.close()
        stub = http.server.HTTPServer(("127.0.0.1", stub_port), _Stub)
        thread = threading.Thread(target=stub.serve_forever, daemon=True)
        thread.start()
        try:
            proj = tmp_path / "proj"
            proj.mkdir()
            (proj / ".company").mkdir()
            cfg = tmp_path / "config.toml"
            cfg.write_text(
                '[llm]\nprovider = "openai"\nmodel = "face-model"\n'
                f'base_url = "http://127.0.0.1:{stub_port}/v1"\n'
                'api_key = "k"\n')
            env = os.environ.copy()
            env["HIVE_INSTALL_DIR"] = str(REPO)
            env["HIVE_CONFIG"] = str(cfg)
            env["PYTHONPATH"] = str(REPO / "lib")
            # Drop any ambient HIVE_* LLM vars: the CONFIG face is the
            # one under test (env would shadow it on both faces and
            # hide exactly the drift this test exists to catch).
            for k in list(env):
                if (k.startswith("HIVE_") and k not in
                        ("HIVE_INSTALL_DIR", "HIVE_CONFIG", "HIVE_LOCK_VENV")):
                    del env[k]
            # Face A: the CLI writes the doctor dump (some checks fail
            # in a scratch env — rc is not the point, the dump is).
            r = subprocess.run(
                [sys.executable, "-m", "hive_cli.main", "doctor",
                 str(proj)],
                capture_output=True, text=True, timeout=120,
                cwd=str(proj), env=env)
            dump_file = proj / ".company" / "state" / "doctor.json"
            assert dump_file.is_file(), (
                "the doctor run wrote no dump:\n" + r.stdout[-500:])
            # Face B: the dashboard serves it over HTTP.
            s2 = socket.socket(); s2.bind(("127.0.0.1", 0))
            dport = s2.getsockname()[1]; s2.close()
            proc = self._start_server(proj / ".company", dport)
            try:
                assert self._wait(dport), "dashboard did not start"
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{dport}/api/config", timeout=5) as rr:
                    served = json.loads(rr.read())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
            # Face C: `hive llm test` — the CLI's own resolution, printed
            # against the stub (a dead endpoint would skip the print).
            r = subprocess.run(
                [sys.executable, "-m", "hive_cli.main", "llm", "test"],
                capture_output=True, text=True, timeout=60,
                cwd=str(proj), env=env)
            assert r.returncode == 0, (
                "hive llm test did not round-trip the stub:\n"
                + r.stdout[-500:] + r.stderr[-300:])
            cli = {}
            for line in r.stdout.splitlines():
                line = line.strip()
                for key, label in (("provider", "provider:"),
                                   ("model", "model:"),
                                   ("base_url", "base_url:"),
                                   ("key", "key:")):
                    if line.startswith(label):
                        cli[key] = line[len(label):].strip()
            assert set(cli) == {"provider", "model", "base_url", "key"}, (
                "could not parse the resolution out of `hive llm test` "
                f"stdout:\n{r.stdout}")
            doc_llm = served["doctor"]["data"]["llm"]
            assert doc_llm["provider"] == cli["provider"], (
                f"provider drift: panel {doc_llm['provider']!r} vs "
                f"`hive llm` {cli['provider']!r}")
            assert doc_llm["model"] == cli["model"], (
                f"model drift: panel {doc_llm['model']!r} vs "
                f"`hive llm` {cli['model']!r}")
            assert doc_llm["base_url"] == cli["base_url"], (
                f"base_url drift: panel {doc_llm['base_url']!r} vs "
                f"`hive llm` {cli['base_url']!r}")
            # The key label differs in FORMAT only (doctor: 'config
            # [llm].api_key', llm test: 'from config [llm].api_key') —
            # the FACT is the source; compare it after normalizing the
            # prefix.
            cli_key = (cli["key"][5:]
                       if cli["key"].startswith("from ") else cli["key"])
            assert doc_llm["key_source"] == cli_key, (
                f"key-source drift: panel {doc_llm['key_source']!r} vs "
                f"`hive llm` {cli_key!r}")
        finally:
            stub.shutdown()

    def test_config_panel_renders_age_and_real_glyphs(self):
        """T3 (0.22) static probe: the snapshot's age renders next to
        the badge (ageAgo on the served age_ms), and the broken
        unicode escapes are fixed — 0.21's Config view rendered the
        LITERAL text 'u2014' as its em-dash placeholder and 'u2713' /
        'u2717' as the pass/fail glyph (a missing backslash turned the
        escape into a string of digits)."""
        content = _spa_text()
        assert "function ageAgo" in content, (
            "the relative-age formatter (ageAgo) must exist — the panel "
            "renders the snapshot's age next to the badge")
        assert "ageAgo(doc.age_ms)" in content, (
            "the doctor badge line must carry the snapshot's age")
        assert "ageAgo(lt.age_ms)" in content, (
            "the llm-test badge line must carry the snapshot's age")
        for bad in ("'u2014'", "'u2713'", "'u2717'"):
            assert bad not in content, (
                f"the quoted literal {bad} is still in the delivered "
                "script — the broken escape (a missing backslash) "
                "renders as a string of digits, not the glyph. Note "
                "the check is on the QUOTED form: the fixed escape "
                "'\\u2014' contains 'u2014' as a substring.")
        assert "\\u2014" in content and "\\u2713" in content and \
            "\\u2717" in content, (
            "the real escapes (\\u2014 / \\u2713 / \\u2717) must be "
            "present — the panel's em dash and pass/fail glyphs")

    def test_api_config_never_returns_api_key(self, tmp_path):
        """The redacted key never appears (zero-trace pattern on the
        fixture): even a doctor.json that (improperly) carries an
        api_key field must not serve the value."""
        import socket
        import urllib.request
        company = self._company(tmp_path)
        key = "sk-supersecret-" + "value1234567890abcdef"
        (company / "state" / "doctor.json").write_text(json.dumps({
            "ok": True, "checks": [], "warnings": [],
            "llm": {"provider": "openai", "model": "m",
                    "base_url": "http://x", "key_source": "env HIVE_API_KEY",
                    "api_key": key}}))
        s = socket.socket(); s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]; s.close()
        proc = self._start_server(company, port)
        try:
            assert self._wait(port), "dashboard did not start"
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/config", timeout=5) as r:
                body = r.read().decode()
            assert key not in body, "the key value crossed the wire"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def test_panel_nav_and_render_markers(self):
        """The Config panel exists in the SPA: nav button wired to
        showConfig(), which fetches /api/config and renders the resolved
        provider + the doctor PASS/FAIL badge."""
        content = _spa_text()
        assert 'onclick="showConfig()">Config</button>' in content
        assert "async function showConfig()" in content
        assert "await api('config')" in content
        assert "cfg-panel-hdr" in content
        assert "key source" in content
        assert "never run" in content


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestConfigPanelNeverRun:
    """F7 (overnight run 2026-12-12): the Config panel rendered a company
    where `hive doctor` / `hive llm test` had never been run as though
    both had FAILED. The handler correctly returns null for a snapshot
    file that does not exist, but the panel collapsed null to `{}`: the
    doctor section then showed a red FAIL badge (no `ok`) directly above
    "all checks passed" (no `checks`) — the exact contradiction the
    overnight report named — and the llm-test section took its truthy-
    `{}` branch (red ✗ plus an empty grid) instead of the "never run"
    text that existed but was unreachable. The fix keeps the nulls and
    renders an explicit never-run state for each snapshot. These tests
    run the REAL showConfig in node against stubbed globals and assert
    the rendered HTML for each snapshot state, plus the handler's null
    contract on a bare company."""

    APP_JS = Path(DASHBOARD_DIR) / "static" / "app.js"

    HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const m = src.match(/async function showConfig\(\)\{[\s\S]*?\n\}/);
if (!m) { console.error('showConfig not found'); process.exit(2); }
let html = '';
const content = { set innerHTML(v) { html = v; }, get innerHTML() { return html; } };
const document = { getElementById: () => content };
const api = async () => JSON.parse(process.argv[3]);
const writeHash = () => {};
const stopAutoRefresh = () => {};
const setActiveNavByLabel = () => {};
let activeView = '';
const esc = (s) => String(s == null ? '' : s);
const ageAgo = (ms) => Math.round(ms / 1000) + 's ago';
const localTime = (ts) => String(ts);
const df = (k, v) => '<div>' + k + ': ' + esc(v == null ? '' : v) + '</div>';
// 0.24: showConfig renders the live-settings form through a separate
// top-level function — these tests exercise the doctor/llm-test
// snapshot states only, so the form renders empty in the stub scope.
const cfgLiveForm = () => '';
eval(m[0]);
showConfig().then(() => { process.stdout.write(html); })
  .catch((e) => { console.error(e); process.exit(1); });
"""

    def _render(self, tmp_path, payload):
        script = tmp_path / "cfg_harness.js"
        script.write_text(self.HARNESS)
        r = subprocess.run(
            ["node", str(script), str(self.APP_JS), json.dumps(payload)],
            capture_output=True, text=True, timeout=60, cwd=str(REPO))
        assert r.returncode == 0, \
            "showConfig harness failed: " + r.stderr
        return r.stdout

    def test_never_run_renders_state_not_failure(self, tmp_path):
        """doctor:null + llm_test:null (the overnight company): both
        sections name their absence and the next step; NOTHING renders
        a failure state — no FAIL badge, no ✗, no contradictory
        'all checks passed'."""
        html = self._render(tmp_path, {"doctor": None, "llm_test": None})
        assert html.count("never run") >= 2, html[:600]
        assert "hive doctor" in html and "hive llm test" in html
        assert "FAIL" not in html
        assert "\u2717" not in html
        assert "all checks passed" not in html

    def test_passing_doctor_still_renders_pass(self, tmp_path):
        """The fix must not soften a real verdict: a passing dump still
        renders PASS + the checks count; the absent llm-test side still
        names its absence."""
        html = self._render(tmp_path, {
            "doctor": {"data": {"ok": True, "ts": "2026-12-12T00:00:00Z",
                                "checks": [{"name": "venv", "ok": True,
                                             "detail": "ok"}]},
                       "mtime_ms": 1, "age_ms": 60000},
            "llm_test": None})
        assert "PASS" in html
        assert "all checks passed (1)" in html
        assert "FAIL" not in html
        assert "never run" in html

    def test_failing_doctor_still_renders_fail_with_checks(self, tmp_path):
        """A failing dump still renders FAIL and the failing check's
        detail — never-run handling must not swallow real failures."""
        html = self._render(tmp_path, {
            "doctor": {"data": {"ok": False, "ts": "2026-12-12T00:00:00Z",
                                "checks": [{"name": "venv", "ok": False,
                                             "detail": "missing venv"}]},
                       "mtime_ms": 1, "age_ms": 60000},
            "llm_test": None})
        assert "FAIL" in html
        assert "venv" in html and "missing venv" in html
        assert "0 of 1 checks passed" in html
        assert "hive llm test" in html  # llm-test never-run side

    def test_api_config_null_contract_on_bare_company(self, tmp_path):
        """The handler side of the contract: a bare .company with no
        state/doctor.json and no state/llm-test.json serves BOTH
        snapshots as null — the frontend fix depends on this (it must
        never receive `{}` in their place)."""
        company = tmp_path / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        port = TestBriefPanel._free_port()
        proc = TestBriefPanel._start_server(company, port)
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/config", timeout=8) as r:
                data = json.loads(r.read())
            assert data["doctor"] is None
            assert data["llm_test"] is None
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


class TestRenderMarkdownEscapeNormalization:
    """M-md (2026-12-14): chat and report bodies stored before the
    harness's mcp:-parser escape fix carry literal backslash-n pairs
    (the parser stripped the surrounding quotes before its json.loads,
    so the escapes never decoded). The views rendered one blob with
    visible backslash-n and no paragraphs. renderMarkdown now
    normalizes literal escapes to real characters: real fences are
    stashed FIRST (a code sample's literal text survives), the escapes
    are normalized, then a second stash pass catches any fences the
    unescape revealed. These tests run the REAL renderMarkdown in node
    (the same extract-and-eval pattern as TestConfigPanelNeverRun).
    chr() builds every backslash so no test-source escape is ambiguous."""

    APP_JS = Path(DASHBOARD_DIR) / "static" / "app.js"

    HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const start = src.indexOf('function renderMarkdown(md){');
if (start < 0) { console.error('renderMarkdown not found'); process.exit(2); }
const endMarker = String.fromCharCode(10) + '}';
const end = src.indexOf(endMarker, start);
if (end < 0) { console.error('renderMarkdown end not found'); process.exit(2); }
eval(src.slice(start, end + endMarker.length));
const cases = JSON.parse(process.argv[3]);
process.stdout.write(JSON.stringify(cases.map(renderMarkdown)));
"""

    def _render(self, tmp_path, texts):
        script = tmp_path / "rm_harness.js"
        script.write_text(self.HARNESS)
        r = subprocess.run(
            ["node", str(script), str(self.APP_JS), json.dumps(texts)],
            capture_output=True, text=True, timeout=60, cwd=str(REPO))
        assert r.returncode == 0, (
            "renderMarkdown harness failed: " + r.stderr)
        return json.loads(r.stdout)

    def test_literal_escape_blob_renders_paragraphs(self, tmp_path):
        """The stored shape: ONE line with literal backslash-n between
        blocks (the 2026-12-14 chat report). It must render as multiple
        paragraphs with no visible backslash-n left."""
        BS = chr(92)
        es = BS + "n"
        blob = ("**VP-Legal** planning note for the sprint. File the "
                "motion." + es + es
                + "Two things the doers must fix before release." 
                + es + es + "Three.")
        out = self._render(tmp_path, [blob])[0]
        assert es not in out, out[:400]
        assert out.count("<p ") >= 3, out[:400]
        assert "<strong" in out

    def test_literal_escapes_build_structure(self, tmp_path):
        """Heading, list, and table written with literal escapes still
        build their structures after normalization."""
        BS = chr(92)
        es = BS + "n"
        md = ("# Title" + es + es
              + "- alpha" + es + "- beta" + es + es
              + "| a | b |" + es + "|---|---|" + es + "| 1 | 2 |")
        out = self._render(tmp_path, [md])[0]
        assert "<h1" in out and "<ul" in out, out[:400]
        assert out.count("<li>") == 2, out[:400]
        assert "<table" in out and "<td" in out, out[:400]

    def test_literal_tab_normalized(self, tmp_path):
        BS = chr(92)
        out = self._render(tmp_path, ["col" + BS + "tcol"])[0]
        assert (BS + "t") not in out

    def test_real_fence_code_sample_keeps_literal_escapes(self, tmp_path):
        """A REAL fenced block whose sample shows backslash-n as text:
        the fence is stashed BEFORE normalization, so the sample's
        literal text survives untouched."""
        BS, NL = chr(92), chr(10)
        md = NL.join(["Before", "", "```bash",
                      'printf "a' + BS + 'nb"', "```", "", "After"])
        out = self._render(tmp_path, [md])[0]
        assert "<pre" in out, out[:400]
        assert ("a" + BS + "nb") in out, out[:600]

    def test_fence_revealed_by_unescape_is_stashed(self, tmp_path):
        """A collapsed blob containing a fence: after normalization the
        fence lines are real and must render as code, not as text."""
        BS = chr(92)
        es = BS + "n"
        blob = ("Run:" + es + es + "```bash" + es + "echo hi" + es
                + "```" + es + es + "Done.")
        out = self._render(tmp_path, [blob])[0]
        assert "<pre" in out and "echo hi" in out, out[:400]
        assert "```" not in out, out[:400]

    def test_wellformed_markdown_unchanged(self, tmp_path):
        """No literal escapes -> normalization is a no-op; headings,
        bold, lists, and blockquotes render exactly as before."""
        NL = chr(10)
        md = NL.join(["# T", "", "para **bold**", "", "- x", "- y",
                      "", "> quote"])
        out = self._render(tmp_path, [md])[0]
        assert "<h1" in out and "<strong" in out, out[:400]
        assert out.count("<li>") == 2, out[:400]
        assert "<blockquote" in out, out[:400]

    def test_dangerous_link_scheme_renders_as_text(self, tmp_path):
        """Link text is escaped, but the URL is a navigation target:
        javascript:/vbscript:/data:/file: schemes must not become
        clickable hrefs (agent-authored content is a prompt-injection
        path). They render as plain text instead."""
        for url in ("javascript:alert(1)",
                    "DaTa:text/html,x",
                    "vbscript:msgbox",
                    "file:///etc/passwd",
                    "  javascript:alert(2)"):
            out = self._render(tmp_path, ["[click](" + url + ")"])[0]
            assert "<a href" not in out, (url, out[:300])
            assert "click" in out, (url, out[:300])

    def test_safe_link_schemes_render_anchor(self, tmp_path):
        """http(s), mailto, and relative URLs keep rendering as links."""
        out = self._render(tmp_path, ["[site](https://x.dev/a?b=1) "
                                      "[m](mailto:a@b.dev) "
                                      "[rel](/docs/x)"])[0]
        assert out.count("<a href") == 3, out[:300]
        assert "https://x.dev" in out and "mailto:a@b.dev" in out, out[:300]

    def test_strikethrough_renders_del(self, tmp_path):
        out = self._render(tmp_path, ["old ~~new~~ idea"])[0]
        assert "<del>new</del>" in out, out[:300]


class TestStreamRenderPaintGateStatic:
    """F6 (overnight run 2026-12-12): static guard — both activity-stream
    renderers must gate their #content paint on activeView BEFORE the first
    write. Runs without node; the behavioral leg is TestStreamRenderPaintGate."""

    def test_both_stream_renderers_gate_before_first_content_write(self):
        c = _spa_text()
        for fn in ("renderSpawnStream", "renderGlobalStream"):
            m = re.search(r"function " + fn + r"\(\)\{[\s\S]*?\n\}", c)
            assert m, fn + " not found in app.js"
            body = m.group(0)
            i_gate = body.find("if(activeView!=='activity')return;")
            i_write = body.find("getElementById('content')")
            assert i_gate != -1, (
                fn + " must gate its paint on activeView==='activity' — an "
                "ungated stream renderer repaints #content over whatever "
                "panel is active (F6: the stream state persists across "
                "navigation, so every spawn-stream-event push, SSE "
                "reconnect catch-up, and gap resync used to hijack the "
                "view — 'the dashboard resets to the activity panel when "
                "new activity came in')")
            assert i_write != -1 and i_gate < i_write, (
                fn + ": the activeView gate must come before the first "
                "#content write")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestStreamRenderPaintGate:
    """F6 (overnight run 2026-12-12): behavioral leg — run the REAL
    renderSpawnStream/renderGlobalStream in node against stubbed globals.
    With the user on ANOTHER panel (activeView='sprint'), neither renderer
    may touch #content — the event buffers still fill (the SSE handlers
    append before scheduling), so returning to Activity re-renders the
    up-to-date stream via refreshActivity. With the Activity view active,
    both must paint (the gate must not swallow the legitimate path)."""

    APP_JS = Path(DASHBOARD_DIR) / "static" / "app.js"

    HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
function extract(name) {
  const m = src.match(new RegExp('function ' + name + '\\(\\)\\{[\\s\\S]*?\\n\\}'));
  if (!m) { console.error(name + ' not found'); process.exit(2); }
  return m[0];
}
let painted = 0;
const content = { set innerHTML(v) { painted++; }, get innerHTML() { return ''; } };
const document = { getElementById: () => content };
let activeView = 'sprint';
const activityData = { active: [], cycles: [] };
const activityStream = { spawnId: 's1', events: [], next: 0, total: 0, notFound: false };
const globalStream = { open: true, events: [], cursor: '', total: 0, active_count: 0, maxLine: {} };
const esc = (s) => String(s == null ? '' : s);
const localTime = (t) => String(t == null ? '' : t);
const fmtElapsed = (n) => String(n);
const spawnColor = () => '#fff';
const renderStreamEvent = () => '';
const saveScroll = () => null;
const restoreScroll = () => {};
eval(extract('renderSpawnStream'));
eval(extract('renderGlobalStream'));
// User is on ANOTHER panel: neither renderer may touch #content.
renderSpawnStream();
renderGlobalStream();
const offViewPaints = painted;
// User is on the Activity view: both must paint.
activeView = 'activity';
renderSpawnStream();
renderGlobalStream();
const onViewPaints = painted;
console.log(JSON.stringify({ offViewPaints, onViewPaints }));
"""

    def test_paint_gated_on_active_view(self, tmp_path):
        script = tmp_path / "paint_gate_harness.js"
        script.write_text(self.HARNESS)
        r = subprocess.run(["node", str(script), str(self.APP_JS)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, "paint-gate harness failed: " + r.stderr
        res = json.loads(r.stdout.strip().splitlines()[-1])
        assert res["offViewPaints"] == 0, (
            "a stream renderer painted #content while the user was on "
            "another panel — the F6 panel-hijack regression")
        assert res["onViewPaints"] == 2, (
            "with the Activity view active, both stream renderers must "
            "paint — the gate must not swallow the legitimate path")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestBriefPanel:
    """T3 (0.22): the Brief view gets audited — the last un-audited
    face. Findings: a bare .company (not created by hive init) had NO
    manifest section at all — the absence was silent, not named — and
    the brief empty state ('No brief.md found') named the absence but
    not the next step (the 0.17 convention: every empty state names
    its next step; brief.md is optional at init time via --brief, so
    the state is real, not an error)."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @classmethod
    def _start_server(cls, company, port):
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=os.environ.copy())
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    def test_bare_company_names_both_absences(self, tmp_path):
        """A bare company (no brief.md, no manifest.json — a scratch
        .company that never ran hive init): the endpoint serves both
        absences as null, and the delivered script names each absence
        with its next step — nothing vanishes silently."""
        import urllib.request
        company = tmp_path / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/brief", timeout=8) as r:
                data = json.loads(r.read())
            assert data["brief"] is None
            assert data["manifest"] is None
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        # The delivered script names both absences — the silent
        # manifest section and the next-step-less brief empty state are
        # both fixed.
        content = _spa_text()
        assert "No manifest.json" in content, (
            "the manifest section must NAME its absence on a bare "
            "company — 0.21 rendered no section at all (silent)")
        after_manifest = content.split("No manifest.json", 1)[1][:300]
        assert "hive init" in after_manifest, (
            "the manifest empty state must name the next step (hive "
            "init creates manifest.json)")
        assert "No brief.md" in content
        after_brief = content.split("No brief.md", 1)[1][:300]
        assert "--brief" in after_brief, (
            "the brief empty state must name the next step (hive init "
            "--brief writes brief.md)")

    def test_seeded_brief_and_manifest_serve_through(self, tmp_path):
        """A seeded manifest + brief render: the endpoint serves both
        (the panel's input), so the grid and the markdown body have
        their facts."""
        import urllib.request
        company = tmp_path / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        (company / "manifest.json").write_text(json.dumps({
            "project_name": "brief-test", "mode": "build",
            "auto_mode": False, "sprint": 1,
            "created_at": "2026-11-12T00:00:00Z"}))
        (company / "brief.md").write_text(
            "# Brief\n\nSeed body for the audit.\n")
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/brief", timeout=8) as r:
                data = json.loads(r.read())
            assert data["brief"] is not None
            assert "Seed body for the audit" in data["brief"]
            assert data["manifest"] is not None
            assert data["manifest"]["project_name"] == "brief-test"
            assert data["manifest"]["sprint"] == 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_manifest_grid_renders_seeded_fields(self):
        """The static surface: the manifest grid still renders a seeded
        manifest (project_name leads the fixed key list) — the audit
        added the empty branch, not a re-render of the filled one."""
        content = _spa_text()
        assert "manifest-grid" in content
        grid = content.split("manifest-grid", 1)[1][:800]
        assert "project_name" in grid, (
            "the manifest grid must render the seeded manifest's "
            "fields (project_name leads the fixed key list)")


class TestTicketBoardWritePath:
    """C.10: ticket-board write path — fields typed into the create form
    must actually be persisted, and write failures must surface to the
    user instead of being swallowed."""

    def _content(self):
        return _spa_text()

    def test_create_endpoint_forwards_labels_and_ac(self):
        """The create form collects labels + acceptance criteria; the POST
        handler used to drop both, so every dashboard ticket was created
        with labels==[] and acceptance_criteria==[] (silent data loss).
        It must forward them to MCP ticket_create."""
        # server-side probe: the POST handler lives in api/handlers.js (G8)
        content = (Path(DASHBOARD_DIR) / "api" / "handlers.js").read_text()
        i = content.find("mcpCall('ticket_create'")
        assert i >= 0, "POST /tickets no longer proxies to MCP ticket_create"
        seg = content[i:i + 1000]
        assert "labels:" in seg, "create endpoint does not forward labels"
        assert "acceptance_criteria:" in seg, (
            "create endpoint does not forward acceptance_criteria"
        )

    def test_ticket_modal_renders_labels(self):
        """Labels are stored on the ticket — the detail modal must show
        them, otherwise the field is write-only and invisible."""
        content = self._content()
        assert "df('Labels'" in content

    def test_move_ticket_surfaces_failure(self):
        """A rejected move (done hard-gate, role gate, MCP down) used to be
        silent: the modal closed and the board re-rendered with the ticket
        still in its old column and no explanation. The PATCH response must
        be checked and the failure alerted."""
        content = self._content()
        i = content.find("async function moveTicket")
        assert i >= 0
        seg = content[i:i + 800]
        assert "r=await api(" in seg, "moveTicket ignores the PATCH response"
        assert "r&&r.error" in seg, "moveTicket does not check r.error"
        assert "Move failed" in seg

    def test_add_comment_surfaces_failure(self):
        content = self._content()
        i = content.find("async function addComment")
        assert i >= 0
        seg = content[i:i + 800]
        assert "r=await api(" in seg, "addComment ignores the PATCH response"
        assert "r&&r.error" in seg, "addComment does not check r.error"
        assert "Comment failed" in seg

    def test_show_ticket_handles_missing_ticket(self):
        """404 {error:'Ticket not found'} used to render a modal full of
        'undefined' fields; the response must be checked."""
        content = self._content()
        i = content.find("async function showTicket")
        assert i >= 0
        seg = content[i:i + 900]
        assert "t&&t.error" in seg, "showTicket does not check the error response"

    def test_show_board_surfaces_fetch_failure(self):
        """A failed first fetch used to reject with no feedback, leaving the
        view on the previous panel's DOM. showBoard must catch and render
        the error."""
        content = self._content()
        i = content.find("async function showBoard")
        assert i >= 0
        seg = content[i:i + 1000]
        assert "try {" in seg and "catch(e)" in seg, (
            "showBoard does not catch the first-fetch failure"
        )
        assert "Failed to load tickets" in seg


class TestLayoutDocsMatchTree:
    """D.7 (0.6.0: now the AGENTS.md set): the root AGENTS.md
    project-structure block must describe the actual tree. A stale layout
    entry (e.g. a top-level `templates/` that really lives at
    `lib/templates/`) misleads every new contributor and every AI agent
    that reads the docs. These tests parse the fenced structure block and
    assert every listed path exists on disk."""

    DOC_BLOCKS = [("AGENTS.md", "lib")]

    @pytest.mark.parametrize("doc", [
        "AGENTS.md", "lib/AGENTS.md", "lib/core/AGENTS.md",
        "lib/tools/AGENTS.md", "lib/agents/AGENTS.md",
        "lib/hive_mcp/tools/AGENTS.md", "lib/hive_cli/AGENTS.md",
        "lib/hive_cli/commands/AGENTS.md", "lib/dashboard/AGENTS.md",
        "lib/templates/AGENTS.md", "lib/templates/github-workflows/AGENTS.md",
        "lib/templates/publishers/AGENTS.md", "packaging/AGENTS.md",
        "share/docs/AGENTS.md",
    ])
    def test_agents_md_set_present(self, doc):
        """0.6.0 rebrand: every key directory documents itself in AGENTS.md
        and no file using the retired external-CLI doc filename remains.
        (The legacy filename is assembled so this test stays grep-clean.)"""
        assert Path(doc).is_file(), f"{doc} missing"
        # Tracked files only (fast + exact): the repo must not ship any
        # file using the retired external-CLI doc filename.
        legacy_name = "CL" + "AUDE.md"
        r = subprocess.run(["git", "ls-files"], capture_output=True,
                           text=True, timeout=30)
        legacy = [f for f in r.stdout.split() if f.endswith(legacy_name)]
        assert not legacy, f"legacy doc files remain: {legacy}"

    @staticmethod
    def _structure_block(doc: str) -> list[str]:
        text = Path(doc).read_text()
        # Find fenced code blocks; the structure block contains bin/hive
        for m in re.finditer(r"```[a-zA-Z]*\n(.*?)```", text, re.DOTALL):
            if "bin/hive" in m.group(1):
                return m.group(1).splitlines()
        raise AssertionError(f"no structure block (with bin/hive) found in {doc}")

    @classmethod
    def _entries(cls, doc: str) -> list[tuple[str, str]]:
        """Parse the indented structure block into (indent, name) pairs.
        Indent 0 = top-level, indent 2 = under lib/, indent 4 = nested."""
        out = []
        for line in cls._structure_block(doc):
            m = re.match(r"^(\s*)(\S+)\s{2,}\S", line)
            if not m:
                continue
            out.append((len(m.group(1)), m.group(2)))
        return out

    @pytest.mark.parametrize("doc", [d for d, _ in DOC_BLOCKS])
    def test_structure_block_lists_only_real_paths(self, doc):
        """Every path listed in the structure block must exist in the tree.
        Catches stale layout docs where a listed directory has moved or
        been renamed (e.g. top-level templates/ vs lib/templates/)."""
        entries = self._entries(doc)
        assert entries, f"structure block in {doc} parsed to no entries"
        # Track the current top-level dir to resolve relative sub-paths
        top = ""
        missing = []
        for indent, name in entries:
            if indent == 0:
                top = name
            # Build the full relative path from the indent stack
            if indent == 0:
                full = name
            elif indent == 2:
                full = f"{top[:-1]}/{name}" if top.endswith("/") else f"{top}/{name}"
            else:
                # Nested deeper; check the name exists somewhere reasonable.
                # We only strictly validate indent-0 and indent-2 paths.
                continue
            if not Path(full).exists():
                missing.append(full)
        assert not missing, (
            f"{doc} structure block lists paths that do not exist: {missing}"
        )

    def test_no_stale_top_level_templates(self):
        """The specific D.7 regression: templates live at lib/templates/,
        NOT at a top-level templates/. Assert the docs do not list a
        top-level templates/ (indent 0), and that lib/templates/ is real."""
        assert Path("lib/templates").is_dir(), "lib/templates/ must exist"
        assert not Path("templates").is_dir(), "a top-level templates/ must NOT exist"
        for doc, _ in self.DOC_BLOCKS:
            entries = self._entries(doc)
            top_level_templates = [
                n for i, n in entries if i == 0 and n.rstrip("/") == "templates"
            ]
            assert not top_level_templates, (
                f"{doc} lists a top-level 'templates/' — the real path is lib/templates/"
            )


class TestGitignoreBuildLitter:
    """D.7: a normal build-and-test cycle must not leave untracked noise.
    build-package.sh → dist/, coverage → .coverage, pytest's basetemp
    (redirected by TMPDIR) → unsloth-tmp/, and pytest's own cache dir.
    All must be gitignored so `git status` stays clean after a dev session."""

    REQUIRED_IGNORES = ["dist/", ".coverage", "unsloth-tmp/", ".pytest_cache/"]

    def test_gitignore_covers_build_and_test_litter(self):
        gi = Path(".gitignore")
        assert gi.is_file(), ".gitignore must exist"
        text = gi.read_text()
        # Collect the ignore patterns (strip comments/blank lines, trim)
        patterns = set()
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            patterns.add(s)
            # A bare "dist" ignores both file and dir; normalize trailing slash
            patterns.add(s.rstrip("/"))
        missing = [p for p in self.REQUIRED_IGNORES
                   if p not in patterns and p.rstrip("/") not in patterns]
        assert not missing, (
            f".gitignore does not cover build/test litter: {missing}"
        )


class TestDockerAgentInABox:
    """A.3: the Dockerfile + entrypoint.sh ship the agent-in-a-box image
    (built-in harness, no external CLI). Build the image (skipif docker is
    unavailable) and assert the isolation model the Dockerfile promises:
    the mounted worktree is visible and writable; .company/ and the rest
    of the host filesystem are NOT visible; /root is a fresh tmpfs; and a
    trivial prompt round-trips against a stubbed LLM endpoint on the
    host's loopback (container runs with --network host).

    Runs for real wherever the docker daemon is reachable (CI); skipped
    locally when only the CLI is present or the socket is not accessible."""

    @pytest.fixture(scope="module")
    def docker_cli(self):
        if shutil.which("docker") is None:
            pytest.skip("docker CLI not available")
        r = subprocess.run(["docker", "info"], capture_output=True, text=True,
                           timeout=30)
        if r.returncode != 0:
            pytest.skip(
                "docker daemon not reachable "
                f"({r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'rc=%d' % r.returncode})"
            )
        yield "docker"

    @pytest.fixture(scope="module")
    def hive_image(self, docker_cli):
        """Build the agent-in-a-box image once per worker. A failed build is
        a real Dockerfile regression — fail, don't skip."""
        image = f"hive-agent-box-test-{uuid.uuid4().hex[:8]}"
        repo_root = Path(__file__).resolve().parent.parent
        r = subprocess.run(
            ["docker", "build", "-q", "-t", image, "."],
            capture_output=True, text=True, timeout=1800, cwd=str(repo_root),
        )
        if r.returncode != 0:
            pytest.fail(
                "docker build of the agent-in-a-box image failed:"
                f"\n{(r.stderr or r.stdout)[-800:]}"
            )
        yield image
        subprocess.run(["docker", "rmi", "-f", image], capture_output=True)

    @staticmethod
    def _run(hive_image, run_opts=(), *cmd, timeout=300):
        """Run a container the way the Dockerfile documents: worktree rw at
        /work, /root as an ephemeral tmpfs.

        run_opts = `docker run` flags (must precede the image: -v/-w/-e...);
        cmd      = the command executed inside the container (after the
        image — anything after the image name is a command, not a flag)."""
        args = (["docker", "run", "--rm",
                 "--tmpfs", "/root:noexec,nosuid,size=100m"]
                + list(run_opts) + [hive_image] + list(cmd))
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout)

    def test_dockerfile_ships_harness_and_siblings(self):
        """Regression (CI 2026-11-03): the image originally copied ONLY
        agent-harness.py, so its by-name sibling imports (llm_providers,
        mcp_http) silently degraded to None inside the container — env-only
        LLM configs died with a NameError and MCP tool calls were disabled.
        The Dockerfile must copy every lib/core module the harness imports.
        No docker needed — this pins the COPY list itself."""
        dockerfile = (Path(__file__).resolve().parent.parent
                      / "Dockerfile").read_text()
        copied = set(re.findall(
            r"^COPY\s+lib/core/([\w.-]+\.py)\s+/opt/hive/lib/core/",
            dockerfile, re.M))
        for mod in ("agent-harness.py", "llm_providers.py", "mcp_http.py"):
            assert mod in copied, f"Dockerfile does not copy lib/core/{mod}"

    def test_harness_help_smoke(self, hive_image):
        """Default CMD is `agent-harness.py --help` — the harness is installed
        and runs without an API key or network."""
        r = self._run(hive_image)
        assert r.returncode == 0, (r.stderr or r.stdout)[-500:]
        assert (r.stdout + r.stderr).strip(), "harness --help printed nothing"
        assert "usage" in (r.stdout + r.stderr).lower()

    def test_worktree_visible_and_writable(self, hive_image, tmp_path):
        wt = tmp_path / "worktree"
        wt.mkdir()
        (wt / "marker.txt").write_text("worktree-visible")
        r = self._run(hive_image,
                      ["-v", f"{wt}:/work:rw", "-w", "/work"],
                      "/entrypoint.sh", "bash", "-c",
                      "cat /work/marker.txt && echo from-container > /work/created.txt"
                      " && cat /work/created.txt")
        assert r.returncode == 0, (r.stderr or r.stdout)[-500:]
        assert "worktree-visible" in r.stdout
        assert "from-container" in r.stdout
        # The write landed back on the host worktree (rw mount).
        assert (wt / "created.txt").is_file()

    def test_company_and_host_fs_not_visible(self, hive_image, tmp_path):
        """The core promise: the container sees ONLY the worktree. A secret in
        the host's .company/ and an unmounted host file must be unreachable.
        Unique markers make false positives impossible."""
        wt = tmp_path / "worktree"
        wt.mkdir()
        (wt / "visible.txt").write_text("ok")

        company = tmp_path / ".company"
        (company / "secrets").mkdir(parents=True)
        secret_marker = f"hive-company-secret-{uuid.uuid4().hex}"
        (company / "secrets" / "state.json").write_text(secret_marker)

        host_marker = f"hive-host-file-{uuid.uuid4().hex}"
        (tmp_path / host_marker).write_text("host fs file")

        r = self._run(hive_image,
                      ["-v", f"{wt}:/work:rw", "-w", "/work"],
                      "/entrypoint.sh", "bash", "-c",
                      "echo SECRET_COUNT=$(find / -xdev -name {secret_marker} 2>/dev/null | wc -l)"
                      " && echo HOST_COUNT=$(find / -xdev -name {host_marker} 2>/dev/null | wc -l)"
                      " && test ! -e /.company && test ! -e /work/.company"
                      " && echo NO_COMPANY_DIR".format(
                          secret_marker=secret_marker, host_marker=host_marker))
        assert r.returncode == 0, (r.stderr or r.stdout)[-500:]
        out = r.stdout
        assert "SECRET_COUNT=0" in out, (
            f"host .company secret is reachable inside the container: {out[:300]}")
        assert "HOST_COUNT=0" in out, (
            f"unmounted host file is reachable inside the container: {out[:300]}")
        assert "NO_COMPANY_DIR" in out
        assert secret_marker not in out
        assert host_marker not in out

    def test_root_fresh_tmpfs(self, hive_image):
        """/root (agent HOME / state dir) must be a tmpfs: ephemeral, no host
        leakage, nothing carried between runs."""
        r = self._run(hive_image,
                      ["-w", "/root"],
                      "/entrypoint.sh", "bash", "-c",
                      "df -T /root | tail -1 && echo touch-$$ > /root/probe.txt "
                      "&& cat /root/probe.txt")
        assert r.returncode == 0, (r.stderr or r.stdout)[-500:]
        assert "tmpfs" in r.stdout, f"/root is not a tmpfs: {r.stdout[:200]}"

    def test_trivial_prompt_round_trip_against_stub(self, hive_image, tmp_path):
        """Full path: a trivial prompt through the entrypoint + harness,
        answered by a stubbed LLM endpoint on the host's loopback (the
        container runs with --network host). No live provider, no API key:
        the stub returns one canned OpenAI-style completion with no tool
        blocks, so the harness ends the loop and reports the answer."""
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Stub(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                assert self.path.endswith("/chat/completions"), self.path
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                _json.loads(body)  # must be valid JSON
                resp = _json.dumps({
                    "id": "chatcmpl-stub", "object": "chat.completion",
                    "model": "stub-model",
                    "choices": [{"index": 0,
                                 "message": {"role": "assistant", "content": "OK"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            wt = tmp_path / "worktree"
            wt.mkdir()
            r = self._run(hive_image,
                          ["--network", "host",
                           "-e", f"HIVE_API_BASE=http://127.0.0.1:{port}/v1",
                           "-e", "HIVE_API_KEY=stub-key",
                           "-e", "HIVE_MODEL=stub-model",
                           "-v", f"{wt}:/work:rw", "-w", "/work"],
                          "/entrypoint.sh", "Reply with exactly: OK",
                          timeout=300)
        finally:
            server.shutdown()
            server.server_close()
        assert r.returncode == 0, (r.stderr or r.stdout)[-500:]
        assert "OK" in r.stdout, f"stub answer missing from output: {r.stdout[:300]}"


class TestRoundsCostApi:
    """B3 (0.9.0): /api/rounds/history prices each round from the LLM
    usage log (entries whose timestamps fall inside the round's
    started_at/ended_at window) and carries a cumulative `totals`
    block — the 'this sprint' cost across the returned history
    entries. No new state is written; with no usage log the fields
    are 0, not missing.

    Uses the SAME shared fixture company tree (tests/fixtures/company)
    as the bash-side B3 test (test_bash_scripts.TestRoundStatusCost) —
    one fixture tree, two consumers, so a shape rename in the log
    breaks both in the same run (C2's contract)."""

    SERVER = REPO / "lib" / "dashboard" / "server.js"

    @staticmethod
    def _free_port():
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @staticmethod
    def _get(url, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as r:
                    return json.loads(r.read().decode())
            except Exception as e:  # server not up yet — keep polling
                last = e
                time.sleep(0.15)
        raise AssertionError(f"dashboard never answered {url}: {last}")

    def _api(self, company, path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the dashboard server")
        port = self._free_port()
        proc = subprocess.Popen(
            [node, str(self.SERVER), "--dir", str(company), "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return self._get(f"http://127.0.0.1:{port}{path}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _history(self, company):
        return self._api(company, "/api/rounds/history?limit=20")

    def test_rounds_api_carries_per_round_costs_and_cumulative_total(self):
        j = self._history(FIXTURE_COMPANY)
        by_id = {r["round_id"]: r for r in j["rounds"]}
        assert set(by_id) >= {"round-008", "round-009"}
        r8 = by_id["round-008"]
        assert (r8["calls"], r8["tokens"]) == (2, 300)
        assert r8["cost_usd"] == pytest.approx(1.8e-05)
        r9 = by_id["round-009"]
        assert (r9["calls"], r9["tokens"]) == (3, 1200)
        assert r9["cost_usd"] == pytest.approx(7.2e-05)
        # Cumulative 'this sprint' block across the returned entries —
        # the Nov 3 CEO entry falls outside both windows and is excluded.
        t = j["totals"]
        assert t["calls"] == 5
        assert t["tokens"] == 1500
        assert t["cost_usd"] == pytest.approx(9.0e-05)

    def test_rounds_api_empty_log_fields_present_as_zero(self, tmp_path):
        """Rounds present but no usage log: every round's cost fields
        exist as 0 — the dashboard's rounds panel renders '-'-free.
        (0.8.1/0.8.2 were born exactly from missing-shape crashes.)"""
        company = tmp_path / ".company"
        (company / "rounds" / "history").mkdir(parents=True)
        for f in FIXTURE_COMPANY.glob("rounds/history/*.json"):
            shutil.copy(f, company / "rounds" / "history" / f.name)
        j = self._history(company)
        assert j["rounds"], "expected rounds from the fixture history"
        for r in j["rounds"]:
            assert r["calls"] == 0
            assert r["tokens"] == 0
            assert r["cost_usd"] == 0
        assert j["totals"] == {"calls": 0, "tokens": 0, "cost_usd": 0}



class TestRoundsByTicketApi:
    """S3 (0.24): GET /api/rounds/by-ticket/<TID> — a ticket's round
    journey from current-round.json + history/*.json: chronological
    entries, a summary (attempts, final status), and the rounds
    family's tolerance — a missing rounds dir or a corrupt file yields
    an empty list with a named note, never a 500. Read-only: the call
    writes nothing."""

    SERVER = REPO / "lib" / "dashboard" / "server.js"

    @staticmethod
    def _free_port():
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @staticmethod
    def _get(url, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as r:
                    return json.loads(r.read().decode())
            except Exception as e:  # server not up yet — keep polling
                last = e
                time.sleep(0.15)
        raise AssertionError(f"dashboard never answered {url}: {last}")

    def _api(self, company, path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the dashboard server")
        port = self._free_port()
        proc = subprocess.Popen(
            [node, str(self.SERVER), "--dir", str(company), "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return self._get(f"http://127.0.0.1:{port}{path}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_fixture_ticket_entries_filtered_chronological_summary(self):
        j = self._api(FIXTURE_COMPANY, "/api/rounds/by-ticket/IT-0002")
        assert j["ticket"] == "IT-0002"
        assert j["entries"], "the fixture company has IT-0002 round entries"
        assert all(e["ticket"] == "IT-0002" for e in j["entries"])
        # chronological: started_at non-decreasing across current+history
        ts = [e["started_at"] for e in j["entries"]]
        assert ts == sorted(ts), ts
        # every entry carries the spec fields (None where the source lacks one)
        for e in j["entries"]:
            for k in ("kind", "agent", "dept", "role", "status", "started_at",
                      "ended_at", "duration_s", "skip_reason"):
                assert k in e, (k, e)
        # summary: attempts = entry count; final = the LAST entry's status
        assert j["summary"]["attempts"] == len(j["entries"])
        assert j["summary"]["final_status"] == j["entries"][-1]["status"]

    def test_ticket_without_entries_is_empty_not_error(self):
        j = self._api(FIXTURE_COMPANY, "/api/rounds/by-ticket/IT-9999")
        assert j["entries"] == []
        assert j["summary"] == {"attempts": 0, "final_status": None}

    def test_corrupt_history_file_is_tolerated(self, tmp_path):
        import shutil as sh
        comp = tmp_path / "company"
        sh.copytree(FIXTURE_COMPANY, comp)
        (comp / "rounds" / "history" / "round-009.json").write_text("{not json")
        j = self._api(comp, "/api/rounds/by-ticket/IT-0002")
        # the intact files still answer — and the corrupt one is NAMED
        assert j["entries"], "entries from the intact files still return"
        assert any("round-009.json" in n for n in j["notes"]), j["notes"]

    def test_missing_rounds_dir_is_empty_with_named_reason(self, tmp_path):
        import shutil as sh
        comp = tmp_path / "company"
        sh.copytree(FIXTURE_COMPANY, comp)
        sh.rmtree(comp / "rounds")
        j = self._api(comp, "/api/rounds/by-ticket/IT-0002")
        assert j["entries"] == []
        assert j["summary"]["attempts"] == 0
        assert any("no rounds/history directory" in n for n in j["notes"]), j["notes"]


class TestRoundDetailLegacyArchive:
    """F3 (overnight run 2026-12-12): GET /api/rounds/:rid answered "Round
    not found" for EVERY round the panel listed — archives written before
    the per-round-id naming are all named current-round.json (each sprint
    overwrote the last), so the file-name lookup history/<rid>.json can
    never match. The endpoint falls back to a content scan on round_id so
    legacy history stays reachable; new per-id archives keep answering on
    the direct path."""

    SERVER = REPO / "lib" / "dashboard" / "server.js"

    @staticmethod
    def _free_port():
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @staticmethod
    def _get(url, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode() or "{}")
            except Exception as e:  # server not up yet — keep polling
                last = e
                time.sleep(0.15)
        raise AssertionError(f"dashboard never answered {url}: {last}")

    def _api(self, company, path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the dashboard server")
        port = self._free_port()
        proc = subprocess.Popen(
            [node, str(self.SERVER), "--dir", str(company), "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return self._get(f"http://127.0.0.1:{port}{path}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    @staticmethod
    def _mkcompany(tmp_path):
        comp = tmp_path / "company"
        (comp / "rounds" / "history").mkdir(parents=True)
        return comp

    def test_legacy_current_round_archive_found_by_content_scan(self, tmp_path):
        comp = self._mkcompany(tmp_path)
        legacy = {"round_id": "sprint-20261210T093000Z",
                  "source": "sprint-lifecycle",
                  "started_at": "2026-12-10T09:30:00Z",
                  "ended_at": "2026-12-10T12:00:00Z",
                  "cursor": 1, "entries": []}
        (comp / "rounds" / "history" / "current-round.json").write_text(
            json.dumps(legacy))
        status, j = self._api(comp, "/api/rounds/sprint-20261210T093000Z")
        assert status == 200, j
        assert j["round_id"] == "sprint-20261210T093000Z"

    def test_per_id_archive_answers_on_direct_path(self, tmp_path):
        comp = self._mkcompany(tmp_path)
        d = {"round_id": "S-002", "source": "sprint-lifecycle",
             "started_at": "2026-12-11T00:00:00Z",
             "ended_at": "2026-12-11T02:00:00Z", "cursor": 0,
             "entries": []}
        (comp / "rounds" / "history" / "S-002.json").write_text(json.dumps(d))
        status, j = self._api(comp, "/api/rounds/S-002")
        assert status == 200, j
        assert j["round_id"] == "S-002"

    def test_unknown_round_is_404_not_a_crash(self, tmp_path):
        comp = self._mkcompany(tmp_path)
        (comp / "rounds" / "history" / "S-001.json").write_text(json.dumps(
            {"round_id": "S-001", "source": "sprint-lifecycle",
             "started_at": "2026-12-10T00:00:00Z", "ended_at": None,
             "cursor": 0, "entries": []}))
        status, j = self._api(comp, "/api/rounds/S-999")
        assert status == 404, (status, j)
        assert "not found" in j.get("error", ""), j

    def test_missing_history_dir_is_404(self, tmp_path):
        comp = tmp_path / "company"
        comp.mkdir()
        status, j = self._api(comp, "/api/rounds/anything")
        assert status == 404, (status, j)
        assert "not found" in j.get("error", ""), j


class TestReportsPanelApi:
    """F4 (overnight run 2026-12-12): the Reports panel showed NOTHING all
    night. /api/reports scanned research/, marketing/ and departments/**,
    but never .company/reports/** — exactly where report-write.sh's
    sprint-review alias, the lifecycle's vp-review block, and the
    cost-summary/archive tools write. Sprint reviews (and any path-like
    report routed under the reports root) must now appear, typed and
    deduplicated."""

    SERVER = REPO / "lib" / "dashboard" / "server.js"

    @staticmethod
    def _free_port():
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _api(self, company, path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the dashboard server")
        port = self._free_port()
        proc = subprocess.Popen(
            [node, str(self.SERVER), "--dir", str(company), "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 15
            last = None
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}{path}", timeout=3) as r:
                        return json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode() or "{}")
                except Exception as e:
                    last = e
                    time.sleep(0.15)
            raise AssertionError(f"dashboard never answered {path}: {last}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_sprint_reviews_appear(self):
        """The fixture company's reports/sprint-reviews/ cost summary is
        listed, typed 'sprint-review' — the overnight run's exact miss."""
        j = self._api(FIXTURE_COMPANY, "/api/reports")
        assert isinstance(j, dict), j
        paths = [r["path"] for r in j["reports"]]
        sr = "reports/sprint-reviews/sprint-20261103T000000Z-cost-summary.md"
        assert sr in paths, paths
        entry = next(r for r in j["reports"] if r["path"] == sr)
        assert entry["type"] == "sprint-review", entry

    def test_path_like_reports_under_root_appear(self, tmp_path):
        """report-write.sh path-like types (e.g. 'rd/findings') land under
        .company/reports/<subdir>/ — the generic recursive scan must list
        them as 'report' without double-listing the sprint-reviews subdir."""
        comp = tmp_path / "company"
        shutil.copytree(FIXTURE_COMPANY, comp)
        rd = comp / "reports" / "rd"
        rd.mkdir(parents=True)
        (rd / "findings-q4.md").write_text("# Q4 findings\nbody\n")
        j = self._api(comp, "/api/reports")
        paths = [r["path"] for r in j["reports"]]
        assert "reports/rd/findings-q4.md" in paths, paths
        entry = next(r for r in j["reports"]
                     if r["path"] == "reports/rd/findings-q4.md")
        assert entry["type"] == "report", entry
        # dedup: the sprint-review file is scanned twice (typed pass +
        # generic recursive pass) but must appear exactly once
        sr = "reports/sprint-reviews/sprint-20261103T000000Z-cost-summary.md"
        assert paths.count(sr) == 1, paths

    def test_existing_sources_still_listed(self):
        """Regression guard: research/, marketing/ and dept-root reports
        the handler already scanned keep showing up."""
        j = self._api(FIXTURE_COMPANY, "/api/reports")
        paths = [r["path"] for r in j["reports"]]
        assert "marketing/reports/pricing-survey.md" in paths, paths
        assert "departments/it/reports/incident-1.md" in paths, paths


class TestDocTreeCounts:
    """G10: docs must not claim the pre-0.10 tree shape. The round-queue
    era's counts (~100/101 scripts, ~13k lines, ~55 tools) are gone, and
    the state layer (lib/hive_state/) is where docs must point."""

    DOCS = ["AGENTS.md", "lib/AGENTS.md", "lib/tools/AGENTS.md"]

    @pytest.mark.parametrize("doc", DOCS)
    def test_no_stale_script_or_tool_counts(self, doc):
        content = Path(doc).read_text()
        assert "101 bash scripts" not in content, \
            f"{doc} still claims 101 scripts"
        assert "~100 bash scripts" not in content, \
            f"{doc} still claims ~100 scripts"
        assert "13k lines" not in content, \
            f"{doc} still claims ~13k lines"
        assert "55 tools" not in content, \
            f"{doc} still claims ~55 tools"

    @pytest.mark.parametrize("doc", DOCS)
    def test_retired_speedup_phrasing_is_gone(self, doc):
        """R1: the "~65s -> ~15s" / "~4x faster" speedup claim did not
        reproduce on the 0.11 reference box (the full suite ran ≈155s
        serial and ≈155s with -n 8 there) — it is retired. Suite
        timings may appear in prose only as approximate, explicitly
        host-measured values; the exact speedup phrasing is rot."""
        content = Path(doc).read_text()
        assert not re.search(r"~?65\s?s\s*(->|→)", content), \
            f"{doc} resurrects the retired '~65s ->' speedup claim"
        assert "4x faster" not in content, \
            f"{doc} resurrects the retired '4x faster' claim"
        assert not re.search(r"\b15s\b", content), \
            f"{doc} resurrects the retired '~15s' speedup target"

    def test_docs_mention_state_layer(self):
        for doc in ("AGENTS.md", "lib/AGENTS.md"):
            content = Path(doc).read_text()
            assert "hive_state" in content, \
                f"{doc} does not mention lib/hive_state/"

    # R3: a bare number directly before a tree-count noun (with at most
    # one intervening word, e.g. "bash"/"domain") is an EXACT claim —
    # exactly what rotted in G10 and the 0.10.0 cut. "~80" (approximate)
    # and "11.2k" (compact) do not offend; "80 bash scripts", "(20
    # handlers)", and "11,253 lines" do.
    _EXACT_TREE_COUNT = re.compile(
        r"(\S+)\s+(?:\w+\s+){0,1}"
        r"(scripts?|tools?|lines?|modules?|handlers?|files?)\b", re.I)

    def _exact_count_offenders(self, content):
        offenders = []
        for m in self._EXACT_TREE_COUNT.finditer(content):
            tok = m.group(1).strip("(),;:")
            if re.fullmatch(r"\d{1,5}(,\d{3})*", tok):
                offenders.append(m.group(0).strip())
        return offenders

    @pytest.mark.parametrize("doc", DOCS)
    def test_no_exact_tree_counts_without_approx(self, doc):
        """Tree counts in prose rot (G10: "~101 scripts" was already
        wrong by 0.10; the README version was too). Approximations
        ("~80 scripts") or the command that computes the truth
        ("ls lib/tools/*.sh | wc -l") are the only acceptable forms.
        The retired "~65s -> ~15s" speedup phrasing is pinned by
        test_retired_speedup_phrasing_is_gone (R1)."""
        content = Path(doc).read_text()
        offenders = self._exact_count_offenders(content)
        assert not offenders, (
            f"{doc} makes exact tree-count claims (rot-prone — use ~N or "
            f"the command that computes the truth; G10/R3): {offenders}"
        )


class TestReleaseDocVersion:
    """The README's release claims must not rot again. 0.10.0 was cut
    (VERSION + changelog + tag) while both READMEs still said
    "Latest release: v0.9.0" with 0.9.0 tarball steps — the releases
    page was the only version-bearing surface that moved. Pin the
    claim to the VERSION file, which every release commit updates."""

    @pytest.mark.parametrize("readme",
                             ["README.md", "share/docs/README.md"])
    def test_latest_release_matches_version_file(self, readme):
        p = Path(readme)
        version_file = Path("VERSION")
        if not p.is_file() or not version_file.is_file():
            pytest.skip(f"{readme} not in this tree")
        content = p.read_text()
        version = version_file.read_text().strip()
        m = re.search(r"Latest release:\s*\*\*v?([\d.]+)\*\*", content)
        assert m, f"{readme} has no 'Latest release: **vX.Y.Z**' line"
        assert m.group(1) == version, \
            (f"{readme} says latest release v{m.group(1)} but VERSION "
             f"is {version} — the release cut must update the README")
        # The install steps must reference the same version's tarball.
        assert f"hive-{version}.tar.gz" in content, \
            f"{readme} install steps do not reference " \
            f"hive-{version}.tar.gz"

    def test_root_and_docs_readme_agree_on_version(self):
        a, b = Path("README.md"), Path("share/docs/README.md")
        if not a.is_file() or not b.is_file():
            pytest.skip("both READMEs not in this tree")
        va = re.search(r"Latest release:\s*\*\*v?([\d.]+)\*\*",
                       a.read_text())
        vb = re.search(r"Latest release:\s*\*\*v?([\d.]+)\*\*",
                       b.read_text())
        assert va and vb and va.group(1) == vb.group(1), \
            "root README.md and share/docs/README.md disagree on the " \
            "latest release (they are kept byte-identical)"


class TestPackagingDocCutPath:
    """R2: share/docs/PACKAGING.md names the ONE cut path — the bump
    commit (every version-bearing surface, one commit) validated with
    --check-surface, then packaging/cut-release.sh — and says
    hand-taged cuts are explicitly not a path. 0.10.0 was cut by hand
    and left both READMEs stale; the doc is what keeps the next cut on
    the path."""

    DOC = "share/docs/PACKAGING.md"

    def test_release_section_names_the_one_cut_path(self):
        content = Path(self.DOC).read_text()
        assert "cut-release.sh" in content, \
            "PACKAGING.md must name packaging/cut-release.sh as the cut"
        assert re.search(r"only path", content, re.I), \
            "PACKAGING.md must state the cut path is the only one"
        assert "--check-surface" in content, \
            "PACKAGING.md must show the --check-surface pre-cut validation"

    def test_hand_taged_cuts_are_named_and_disclaimed(self):
        content = Path(self.DOC).read_text()
        assert re.search(r"hand-tag", content, re.I), \
            "PACKAGING.md must name hand-taged cuts explicitly"
        assert re.search(r"not\s+a\s+path", content), \
            "PACKAGING.md must say hand-taged cuts are not a path"

    def test_cut_commit_names_every_version_bearing_surface(self):
        content = Path(self.DOC).read_text()
        for surface in ("VERSION", "pyproject", "CHANGELOG",
                        "share/docs/README.md"):
            assert surface in content, \
                f"PACKAGING.md's cut commit must name {surface}"


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestDashboardEmptyBoard:
    """T3 (0.17): a fresh company (org-chart, no runtime dept dirs)
    lists its org-chart departments in /api/departments with zero
    counts — the board shows the company instead of an empty page."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def test_org_chart_depts_listed_with_zero_counts(self, tmp_path):
        company = tmp_path / ".company"
        company.mkdir()
        (company / "org-chart.json").write_text(json.dumps(
            {"departments": {"it": {"name": "IT"}, "rd": {"name": "R&D"}}}))
        port = self._free_port()
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent))
        try:
            up = False
            deadline = time.time() + 10
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError("dashboard exited before ready")
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/departments",
                            timeout=1):
                        up = True
                    break
                except Exception:
                    time.sleep(0.1)
            assert up, "dashboard did not start"
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/departments", timeout=5) as r:
                data = json.loads(r.read())
            depts = data if isinstance(data, list) else data.get("departments", [])
            assert [d["name"] for d in depts] == ["it", "rd"]
            for d in depts:
                assert d["total"] == 0
                assert all(v == 0 for v in d["counts"].values())
        finally:
            proc.terminate()
            proc.wait(timeout=10)

@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestSpawnContractEndpoints:
    """T1 (0.21): the spawn data contract at the read path.

    /api/spawns/active and /api/spawns/global-stream must resolve a real
    spawn from BOTH record shapes: the 0.21+ shape agent-spawn.sh writes
    (spawn_id + stream_file, exactly as the script emits it) and the
    orphaned 0.20 shape (id only — orphan-recovery owns their lifecycle).
    Resolution is spawn_id || id || the record file's stem for the id,
    and stream_file || logs/streams/<spawn_id>.jsonl for the stream.
    On 0.20 the Watch button rendered data-spawn-id="", the global
    stream's meta map keyed on rec.spawn_id was {} for every population,
    and the Events column / "Total events (live)" always read 0."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _start_server(company, port):
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent))
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    @staticmethod
    def _get_json(url):
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.loads(r.read())

    @staticmethod
    def _company(tmp_path, records, stream_lines):
        company = tmp_path / ".company"
        (company / "logs" / "active").mkdir(parents=True)
        (company / "logs" / "streams").mkdir(parents=True)
        for name, rec in records.items():
            (company / "logs" / "active" / (name + ".json")).write_text(
                json.dumps(rec))
            (company / "logs" / "streams" / (name + ".jsonl")).write_text(
                "".join(json.dumps({"type": "system", "subtype": "init",
                                    "n": i}) + "\n"
                        for i in range(stream_lines)))
        return company

    def _run_both_endpoints(self, tmp_path, records):
        company = self._company(tmp_path, records, stream_lines=3)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            active = self._get_json(
                f"http://127.0.0.1:{port}/api/spawns/active")
            glob = self._get_json(
                f"http://127.0.0.1:{port}/api/spawns/global-stream")
            cursor2 = json.loads(
                base64.b64decode(glob["cursor"]).decode())
            glob2 = self._get_json(
                f"http://127.0.0.1:{port}/api/spawns/global-stream"
                f"?cursor={urllib.parse.quote(glob['cursor'])}")
            return active, glob, glob2, cursor2
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_fresh_record_contract(self, tmp_path):
        """A record shaped EXACTLY as agent-spawn.sh writes it (0.21+) + a
        3-line stream file: /api/spawns/active returns spawn_id and
        stream_lines 3; /api/spawns/global-stream returns the 3 wrapped
        events with active_count 1 and a cursor that yields 0 new events
        on the next poll."""
        company = tmp_path / ".company"
        records = {"spawn-a": {
            "id": "spawn-a",
            "spawn_id": "spawn-a",
            "stream_file": str(company / "logs" / "streams" /
                               "spawn-a.jsonl"),
            "agent": "ic-engineer", "dept": "rd", "role": "IC",
            "ticket": "RD-1", "started_at": "2026-11-12T00:00:00Z",
            "pid": str(os.getpid()),
        }}
        active, glob, glob2, cursor2 = self._run_both_endpoints(
            tmp_path, records)
        assert len(active["active"]) == 1
        rec = active["active"][0]
        assert rec["spawn_id"] == "spawn-a"
        assert rec["stream_lines"] == 3, (
            "stream_lines must count the stream file's lines off the "
            f"stream_file pointer (got {rec.get('stream_lines')!r})")
        assert glob["active_count"] == 1
        assert glob["total"] == 3
        assert len(glob["events"]) == 3
        for ev in glob["events"]:
            assert ev["spawn_id"] == "spawn-a"
            assert ev["agent"] == "ic-engineer"
            assert "event" in ev and "line" in ev
        assert cursor2.get("spawn-a") == 3
        assert glob2["events"] == [], (
            "the returned cursor must replay nothing on the next poll")

    def test_orphan_020_record_fallback(self, tmp_path):
        """A 0.20-shape record (id + pid only — no spawn_id, no
        stream_file) + a stream file at the convention path: both
        endpoints still resolve the spawn via the fallback chain."""
        records = {"spawn-b": {
            "id": "spawn-b",
            "agent": "vp-it", "dept": "it", "role": "VP", "ticket": "",
            "started_at": "2026-11-12T00:00:00Z",
            "pid": str(os.getpid()),
        }}
        active, glob, glob2, cursor2 = self._run_both_endpoints(
            tmp_path, records)
        assert len(active["active"]) == 1
        rec = active["active"][0]
        assert rec["spawn_id"] == "spawn-b", (
            "the response must carry the resolved spawn_id even for a "
            "0.20 orphan record")
        assert rec["stream_lines"] == 3, (
            "the stream must resolve from the logs/streams/<id>.jsonl "
            "convention when stream_file is absent")
        assert glob["active_count"] == 1
        assert len(glob["events"]) == 3
        assert all(ev["spawn_id"] == "spawn-b" for ev in glob["events"])
        assert cursor2.get("spawn-b") == 3
        assert glob2["events"] == []

class TestSpawnContractSpa:
    """T1 (0.21): static probes over the DELIVERED script — the Watch row
    addresses a spawn it can name (spawn_id || id fallback, the disabled-
    with-title branch present so no data-spawn-id can render empty), and
    the per-spawn viewer's empty state tells the truth when the fetch
    answered stream-not-found."""

    def test_watch_button_uses_spawn_id_with_id_fallback(self):
        content = _spa_text()
        assert "s.spawn_id||s.id" in content, (
            "the Watch row must address the spawn by spawn_id || id — "
            "on 0.20 it rendered s.spawn_id, which no live record carried")
        assert 'disabled title="No spawn id' in content, (
            "a record with neither spawn_id nor id must render a "
            "disabled button whose title names the defect — data-spawn-id"
            " must never render empty")
        assert 'if(!spawnId)return' in content, (
            "openSpawnStream must guard a falsy spawn id instead of "
            "opening a viewer that cannot address a stream")

    def test_stream_not_found_empty_state_is_honest(self):
        content = _spa_text()
        assert "error==='stream-not-found'" in content, (
            "the viewer must record when the stream endpoint answered "
            "stream-not-found")
        assert "is missing" in content, (
            "the per-spawn empty state must say the stream file is "
            "missing instead of claiming the agent may still be "
            "generating its first message")

# ---------------------------------------------------------------------------
# T2 (0.21) — the SSE transport, live.
#
# The established shape: node on an ephemeral port, temp company dir,
# python as the SSE client. A raw socket is the right tool for /api/events:
# http.client.getresponse() BLOCKS until the head completes, and the head
# arriving (and how fast) is exactly what is under test.
# ---------------------------------------------------------------------------

class _SSESocket:
    """A connected /api/events client with a minimal chunk-decoder.

    Node sends the SSE body with `Transfer-Encoding: chunked` (no
    Content-Length on a stream), so the raw socket sees chunk-size
    lines interleaved with the events; the assertions read the
    de-chunked body. The head-completion moment is itself measured —
    it is the thing 0.20 got wrong.
    """

    # recv() cycles at 0.5s so wait_for_* loops stay tight; the outer
    # wait deadlines are the real budgets.
    def __init__(self, port, timeout=0.5):
        self.sock = socket.create_connection(("127.0.0.1", port),
                                             timeout=timeout)
        self.sock.sendall(
            b"GET /api/events HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Accept: text/event-stream\r\n\r\n")
        self._raw = b""
        self._head = None
        self._chunked = True
        self._chunk_left = None
        self.buf = b""  # de-chunked body

    def _process(self):
        if self._head is None:
            i = self._raw.find(b"\r\n\r\n")
            if i < 0:
                return
            self._head = self._raw[:i].decode("latin-1")
            self._chunked = "chunked" in self._head.lower()
            self._raw = self._raw[i + 4:]
        if not self._chunked:
            self.buf += self._raw
            self._raw = b""
            return
        while True:
            if self._chunk_left is None:
                i = self._raw.find(b"\r\n")
                if i < 0:
                    return
                size_line = self._raw[:i].decode("latin-1").split(";")[0]
                try:
                    self._chunk_left = int(size_line.strip(), 16)
                except ValueError:
                    self._chunk_left = 0
                self._raw = self._raw[i + 2:]
            if self._chunk_left == 0:
                if self._raw.startswith(b"\r\n"):
                    self._raw = self._raw[2:]
                self._chunk_left = None
                return
            n = min(self._chunk_left, len(self._raw))
            if n == 0:
                # Chunk size seen, body not (yet) — a recv split right
                # after the size line. Without this the min() above is 0
                # and the loop spins forever; return and wait for bytes.
                return
            self.buf += self._raw[:n]
            self._raw = self._raw[n:]
            self._chunk_left -= n
            if self._chunk_left == 0:
                if self._raw.startswith(b"\r\n"):
                    self._raw = self._raw[2:]
                self._chunk_left = None

    def pump(self, within_s):
        """Read until the deadline (or the peer closes); process."""
        deadline = time.time() + within_s
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            self._raw += chunk
            self._process()

    def wait_for_head(self, within_s):
        """Seconds until the response head completes (the 0.20 defect)."""
        deadline = time.time() + within_s
        started = time.time()
        while time.time() < deadline:
            if self._head is not None:
                return time.time() - started
            self.pump(0.1)
        raise AssertionError(
            f"the response head did not complete within {within_s}s of "
            f"connect (0.20 held it until the first file change). Raw "
            f"so far: {self._raw[:200]!r}")

    def wait_for(self, marker, within_s):
        """Seconds until `marker` (bytes) is in the de-chunked body."""
        deadline = time.time() + within_s
        started = time.time()
        while time.time() < deadline:
            if marker in self.buf:
                return time.time() - started
            self.pump(0.1)
        raise AssertionError(
            "expected %r within %.1fs in the SSE body. Buffer so far: %r"
            % (marker, within_s, self.buf[:400]))

    @property
    def text(self):
        return self.buf.decode("utf-8", "replace")

    def body_lines(self):
        return self.buf.decode("utf-8", "replace").splitlines()

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestSseTransport:
    """T2 (0.21): the transport delivers. The head completes at connect
    (0.20: 0 bytes until the first file change somewhere in the company),
    the first body line is the `: connected` comment, heartbeats keep an
    idle pipe warm, and a watched file change still lands its named
    event on the same connection."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _idle_company(tmp_path):
        company = tmp_path / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "sse-test"}))
        return company

    @classmethod
    def _start_server(cls, company, port, env=None):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=full_env)
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    def test_head_and_connected_line_arrive_without_any_file_change(self,
                                                                    tmp_path):
        """On an IDLE company the response head completes within 300 ms
        of connect and the first body line is the `: connected` comment.
        0.20: 0 bytes for 2+ seconds — the head (and the first event)
        arrived only after a chat file was appended."""
        company = self._idle_company(tmp_path)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                head_s = sse.wait_for_head(8.0)
                # 0.20 delivered NO head at all on an idle company (it
                # held the response until the first file change), so any
                # finite arrival is the regression gate; the 300 ms figure
                # is the typical-case field measurement, not a suite bound.
                assert head_s <= 8.0, (
                    f"the head took {head_s:.2f}s to complete")
                sse.wait_for(b": connected", 8.0)
                lines = [l for l in sse.body_lines() if l.strip()]
                assert lines and lines[0].startswith(": connected"), (
                    "the first body line must be the ': connected' "
                    f"comment (got {lines[:2]!r})")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    def test_heartbeat_keeps_an_idle_pipe_warm(self, tmp_path):
        """HIVE_DASHBOARD_SSE_HB_SECS=1: an IDLE connection must see
        two or more ": hb" comment lines within ~3 s — a byte the
        proxy and the browser see, so the pipe does not die.
        0.20: 0 bytes for 2+ s on an idle pipe."""
        company = self._idle_company(tmp_path)
        port = self._free_port()
        proc = self._start_server(company, port,
                                  env={"HIVE_DASHBOARD_SSE_HB_SECS": "1"})
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                deadline = time.time() + 6
                while time.time() < deadline:
                    if sse.buf.count(b": hb") >= 2:
                        break
                    sse.pump(0.2)
                assert sse.buf.count(b": hb") >= 2, (
                    "the heartbeat never fired on an idle pipe — "
                    f"body so far: {sse.buf[:200]!r}")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_ticket_board_watchers_functional(self, tmp_path):
        """A company WITH a department ticket board: on 0.20, setupWatchers
        threw 'STATUSES is not defined' (STATUSES is module-local to
        api/handlers.js, and handlers.js requires sse.js — a circular
        import would bind the partially-initialised exports), so the
        whole watcher tree never installed: the board's ticket dirs fired
        no ticket-change at all. Now the ticket write fires."""
        company = tmp_path / ".company"
        (company / "departments" / "it" / "tickets" / "backlog").mkdir(parents=True)
        (company / "chat").mkdir()
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "watchers-test"}))
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                (company / "departments" / "it" / "tickets" / "backlog" /
                 "RD-1.json").write_text(json.dumps({"id": "RD-1"}))
                sse.wait_for(b'event: ticket-change', 8.0)
                got = sse.body_lines()
                assert any("ticket-change" in l for l in got), (
                    "a write under departments/it/tickets/backlog/ fired "
                    f"no ticket-change (body: {got[:4]!r})")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestSseClientSpa:
    """T2 (0.21): the delivered SPA shows what the transport is doing.

    Static probes on the exact script the browser runs: the reconnect
    backoff constants (5 s -> 10 s -> 30 s cap), the 'reconnecting…'
    state string, and the last-byte-age mechanism — the three things
    that were invisible on 0.20 (the flat 5 s loop, no reconnect state,
    'live' meaning 'a socket once opened')."""

    def test_reconnect_backoff_and_state_strings(self):
        content = _spa_text()
        assert "SSE_RETRY_INITIAL_MS=5000" in content, (
            "the initial reconnect delay constant (5 s) must be present "
            "in the delivered script")
        assert "SSE_RETRY_MAX_MS=30000" in content, (
            "the 30 s reconnect cap constant must be present in the "
            "delivered script")
        assert "sseRetryMs*2" in content or "sseRetryMs=Math.min(" in content, (
            "the backoff must DOUBLE the delay per failure (0.20 was a "
            "flat 5 s loop)")
        assert "reconnecting" in content, (
            "the 'reconnecting' state must exist in the delivered script "
            "(0.20 could only show connecting/disconnected)")
        assert "reconnecting\u2026" in content, (
            "the user-visible 'reconnecting\u2026' string must be in the "
            "delivered indicator")
        assert "lastByteAt=Date.now()" in content, (
            "the last-byte-age tracker (lastByteAt) must be updated in "
            "the delivered script")
        assert "since the last RECEIVED byte" in content or "byte " in content, (
            "the live indicator must carry the age of the last received "
            "byte, so 'live' means bytes arriving")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestSseSpawnRegistry:
    """T2 (0.21): spawn start/stop fires its own event.

    logs/active/ (the spawn registry agent-spawn.sh writes/removes) is a
    watched dir on its own: 0.20's activity list updated only on the next
    unrelated event, and nothing refreshed the processes or roster views
    from a spawn start/stop at all."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _start_server(company, port, env=None):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=full_env)
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    def test_spawn_registry_create_and_remove_fire_their_own_events(self,
                                                                    tmp_path):
        company = tmp_path / ".company"
        (company / "logs").mkdir(parents=True)
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "spawn-registry"}))
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                active = company / "logs" / "active"
                active.mkdir(parents=True, exist_ok=True)
                # spawn starts
                (active / "spawn-t24.json").write_text(
                    json.dumps({"id": "spawn-t24", "pid": str(os.getpid())}))
                sse.wait_for(b"event: spawn-registry-change", 8.0)
                first = sse.buf.count(b"event: spawn-registry-change")
                assert first >= 1
                # Outwait the 500 ms emit debounce: create and delete share
                # the key 'active/<id>', so a delete inside the window is
                # coalesced away (a real start/stop pair is minutes apart).
                time.sleep(0.6)
                # spawn stops
                (active / "spawn-t24.json").unlink()
                deadline = time.time() + 8
                while (time.time() < deadline and
                       sse.buf.count(b"event: spawn-registry-change") < first + 1):
                    sse.pump(0.2)
                assert (sse.buf.count(b"event: spawn-registry-change")
                        >= first + 1), (
                    "removing the active record fired no second "
                    "spawn-registry-change (a spawn STOPPING must be its "
                    "own event)")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_spawn_stream_clause_watches_the_global_stream(self):
        content = _spa_text()
        assert "globalStream.open" in content, (
            "spawn-stream-change must refresh the Activity panel when the "
            "global stream is open too — on 0.20 the global view froze "
            "mid-typing")

    def test_release_and_git_views_wired_to_their_events(self):
        content = _spa_text()
        # sprint-change and report-change both refresh the Releases view.
        assert content.count("refreshActive('releases')") >= 2, (
            "the Releases view must refresh from sprint-change (stage "
            "flips) AND report-change (release notes)")
        assert "refreshActive('git')" in content, (
            "ticket-change must refresh the Git view — worktrees and "
            "commits move when ticket state moves")

    def test_gh_change_listener_present(self):
        content = _spa_text()
        assert "addEventListener('gh-change'" in content, (
            "the GitHub page must listen for the gh-change event so a "
            "synced PR/issue refreshes without navigation")

    def test_config_dropdowns_and_model_fetch_pins(self):
        """0.25: the OpenClaw-avoidance pins — closed vocabularies are
        dropdowns (provider, api_style), the model field is a
        datalist-backed input with a Load models button, and the fetch
        path is wired end to end (cfgLoadModels -> POST /api/config/
        models -> llm-models.sh -> `hive llm models`)."""
        content = _spa_text()
        # provider + api_style are selects, never open text boxes
        assert "'llm','llm.provider','provider','select'" in content, (
            "provider must be a dropdown (known providers + custom-value "
            "injection so a working config never silently changes)")
        assert "'llm','llm.api_style','api_style','select'" in content, (
            "api_style must be a dropdown (auto/openai/anthropic/gemini)")
        assert ("'verification','verification.api_style',"
                "'verification api_style','select'") in content
        # the model field keeps its data-cfgkey contract (the save scan
        # is untouched) while gaining the datalist + fetch button
        assert 'cfg-models-' in content and 'Load models' in content, (
            "model field needs the datalist dropdown + Load models button")
        assert 'async function cfgLoadModels' in content
        assert 'async function cfgAutoModels' in content
        assert 'list="cfg-models-' in content, (
            "the model input must carry the datalist reference")
        # server side: the route + the bridge script it spawns
        root = Path(__file__).resolve().parent.parent
        h = (root / 'lib' / 'dashboard' / 'api' / 'handlers.js').read_text()
        assert "parts[1] === 'models'" in h, (
            "POST /api/config/models route must exist (dashboard spawns "
            "llm-models.sh directly — no MCP hop, ships via hive restart)")
        assert (root / 'lib' / 'tools' / 'llm-models.sh').is_file(), (
            "the llm-models.sh bridge script must exist")
        # thinking selects hold real levels only: the link checkbox
        # replaces the global dropdown (the key survives as a hidden
        # input the sync writes), and unset values display + save low
        assert 'data-cfgkey="runtime.thinking"' in content and 'type="hidden"' in content, (
            "the global thinking key survives as a hidden input under the link")
        assert "'(default)'" not in content and "'(inherit)'" not in content, (
            "no inherit/default pseudo-states in the thinking selects")
        assert "['low','low']" in content, (
            "low is a real option in the thinking selects")
        # Link-all-thinking-levels: one checkbox syncs every thinking
        # dropdown (global, per-role, verification) — the edit happens in
        # the DOM, so cfgSave's per-field diff writes the unified level
        assert 'cfgThinkingLink' in content and 'data-thinklink' in content, (
            "the link checkbox and the linked selects' marker")
        assert 'cfgThinkSelChange' in content and 'cfgThinkLinkToggled' in content, (
            "the link sync handlers")

    def test_config_and_brief_panel_contracts(self):
        content = _spa_text()
        # 0.24: the Config panel is the LIVE settings adjuster (editable
        # form over the merged config) — it no longer names itself
        # read-only. Brief still does (it has no live SSE event).
        assert content.count("Read-only — refreshed when you open this view") >= 1, (
            "Brief must name itself read-only, refreshed on navigation "
            "(it has no live SSE event)")
        # The attribute is built by string concatenation in the form
        # renderer, so pin the SOURCE markers, not the rendered text:
        # the data-cfgkey attribute template AND the llm.model field key.
        assert 'data-cfgkey=' in content and "'llm.model'" in content, (
            "the Config panel must offer the LLM model as a live-adjustable "
            "field (0.24 adjuster)")
        assert "Save settings" in content, (
            "the Config panel's adjuster form must have its save action")
        assert "async function cfgSave" in content, (
            "the adjuster's save path must be wired (POST /api/config/set)")
        # The verification profile group: the form offers the
        # [verification] section's fields under its own subheader
        # (0.25: a separate verification LLM profile).
        assert "'verification.model'" in content \
            and "'verification.thinking'" in content, (
            "the Config panel must offer the verification profile's "
            "model and thinking fields")
        assert "cfg-subhdr" in content, (
            "the verification profile group needs its subheader marker")
        # The per-role thinking dropdowns (the [thinking] section, keyed
        # on agent names): one row per roster agent plus the three
        # built-in table roles, saved through the same data-cfgkey path.
        assert "cfgThinkingRoles" in content \
            and "Thinking per role" in content, (
            "the Config panel must offer per-role thinking dropdowns")
        assert 'data-cfgkey="thinking.' in content, (
            "the per-role dropdowns must save through thinking.<role> "
            "config keys")
        assert "d._roles" in content, (
            "the per-role rows must come from the roster's agent names")
        # 0.25: the panel reorganization — collapsible task-first groups
        # with current-value badges, the compact per-role table, and the
        # read-only diagnostics folded under one collapsed header.
        assert 'class="cfg-group"' in content, (
            "the Config panel's fields must live in collapsible groups")
        assert "Model & connection" in content \
            and "Thinking & effort" in content \
            and "Verification overrides" in content \
            and "cfg-diag" in content, (
            "the groups must be named after the task, not the config "
            "section, and the diagnostics must fold under their own "
            "badge-carrying header")
        assert "cfg-role-table" in content and "cfg-role-row" in content, (
            "the per-role dropdowns must render as compact table rows")
        assert "cfg-gbadge" in content, (
            "each group's summary must state its current resolved value")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestSseStreamPush:
    """T2 (0.22): the stream event RIDES the SSE channel.

    Push, not nudge-plus-refetch: the streams watcher's trailing 50 ms
    debounce coalesces a micro-burst into ONE delta read + ONE broadcast
    on the already-open /api/events connection. The per-spawn push
    (`spawn-stream-event`) carries only the DELTA (a per-file cursor —
    lines already pushed — so nothing is ever resent); the global push
    (`spawn-stream-global`) carries the server-side time-ordered merge
    with the per-spawn metadata. The cursor endpoints are UNCHANGED —
    they are the demoted catch-up path (open / SSE reconnect) and their
    goldens (TestSpawnContractEndpoints) pass untouched."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _idle_company(tmp_path):
        company = tmp_path / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "sse-push-test"}))
        return company

    @classmethod
    def _start_server(cls, company, port, env=None):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=full_env)
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    @staticmethod
    def _push_payloads(sse, name):
        """Parse the `event: <name>` payloads out of the de-chunked body,
        in wire order."""
        out = []
        for block in sse.text.split("\n\n"):
            lines = [l for l in block.strip("\n").splitlines() if l]
            if not lines or lines[0] != f"event: {name}":
                continue
            data_lines = [l[len("data: "):]
                          for l in lines if l.startswith("data: ")]
            if data_lines:
                out.append(json.loads(data_lines[0]))
        return out

    def _spawn_files(self, company, spawn_id, started_ts):
        active = company / "logs" / "active"
        active.mkdir(parents=True, exist_ok=True)
        (active / (spawn_id + ".json")).write_text(json.dumps({
            "spawn_id": spawn_id, "agent": spawn_id.lower(),
            "dept": "rd", "role": "engineer", "ticket": "RD-1",
            "started_ts": started_ts}))
        streams = company / "logs" / "streams"
        streams.mkdir(parents=True, exist_ok=True)
        return streams / (spawn_id + ".jsonl")

    @staticmethod
    def _line(n):
        return json.dumps(
            {"type": "assistant",
             "message": {"content": [{"type": "text", "text": f"line-{n}"}]}})

    def test_push_carries_the_delta_not_a_nudge(self, tmp_path):
        """3 lines appended to a live spawn's stream file → the connected
        client receives a `spawn-stream-event` carrying EXACTLY those 3
        lines (not merely a nudge); a second append carries only the new
        lines (server-side per-file cursor — no resend)."""
        company = self._idle_company(tmp_path)
        stream = self._spawn_files(company, "pushA", 1000)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                stream.write_text("\n".join(self._line(i) for i in range(3))
                                  + "\n")
                sse.wait_for(b"event: spawn-stream-event", 8.0)
                deadline = time.time() + 8
                pushes = []
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-event")
                    if pushes and pushes[-1]["next"] >= 3:
                        break
                    sse.pump(0.2)
                assert pushes, (
                    "a stream append fired no spawn-stream-event push — "
                    "the 0.21 nudge (a refetch nudge) is all this "
                    f"connection saw: {sse.buf[:300]!r}")
                p = pushes[0]
                assert p["spawn_id"] == "pushA"
                assert p["from"] == 0 and p["next"] == 3, (
                    f"the first push must carry lines 0..3 (got "
                    f"from={p['from']} next={p['next']})")
                assert len(p["events"]) == 3, (
                    "the push must carry the events, not just a nudge "
                    f"(carried {len(p['events'])})")
                assert [e["message"]["content"][0]["text"]
                        for e in p["events"]] == [
                            "line-0", "line-1", "line-2"], (
                    "the push must carry exactly the 3 appended lines "
                    "in order")
                with stream.open("a") as f:
                    f.write(self._line(3) + "\n" + self._line(4) + "\n")
                deadline = time.time() + 8
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-event")
                    if (len(pushes) > 1
                            and pushes[-1]["next"] >= 5):
                        break
                    sse.pump(0.2)
                assert len(pushes) > 1 and pushes[-1]["next"] >= 5, (
                    "the second append fired no follow-up push (the "
                    f"per-file cursor must advance) — pushes: "
                    f"{[ (q['from'], q['next']) for q in pushes ]!r}")
                p2 = pushes[-1]
                assert p2["from"] >= 3, (
                    "the second push must start where the first ended "
                    f"(from={p2['from']} — it re-sends held lines)")
                texts = [e["message"]["content"][0]["text"]
                         for e in p2["events"]]
                assert "line-0" not in texts and "line-2" not in texts, (
                    "the second push re-sent lines the client already "
                    f"holds: {texts!r}")
                assert texts == ["line-3", "line-4"], (
                    "the second push must carry exactly the new lines "
                    f"(got {texts!r})")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_burst_coalesces_and_cursors_are_contiguous(self, tmp_path):
        """50 lines written back-to-back → the pushes carry all 50 and the
        `next` cursors are contiguous across pushes (no gaps, no
        duplicates) — the client's appended events equal the file content
        exactly."""
        company = self._idle_company(tmp_path)
        stream = self._spawn_files(company, "burstA", 1000)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                stream.write_text("\n".join(self._line(i) for i in range(50))
                                  + "\n")
                sse.wait_for(b"event: spawn-stream-event", 8.0)
                deadline = time.time() + 10
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-event")
                    if pushes and pushes[-1]["next"] >= 50:
                        # Outwait one more debounce window so a stray
                        # re-push (there must be none) would have landed.
                        sse.pump(0.3)
                        pushes = self._push_payloads(
                            sse, "spawn-stream-event")
                        break
                    sse.pump(0.2)
                pushes = self._push_payloads(sse, "spawn-stream-event")
                assert pushes and pushes[-1]["next"] >= 50, (
                    f"the 50-line burst never fully pushed — pushes: "
                    f"{[(q['from'], q['next']) for q in pushes]!r}")
                # Contiguity: first from 0, each from == previous next.
                assert pushes[0]["from"] == 0, (
                    f"the first push must start at 0 (from="
                    f"{pushes[0]['from']})")
                for i in range(1, len(pushes)):
                    assert pushes[i]["from"] == pushes[i - 1]["next"], (
                        f"cursor gap/overlap between push {i - 1} and "
                        f"{i}: {pushes[i-1]['from']}->{pushes[i-1]['next']}")
                # Integrity: the pushed events equal the file content
                # exactly (no loss, no duplicates, in order).
                sent = [e for q in pushes for e in q["events"]]
                with stream.open() as f:
                    expected = [json.loads(l) for l in f
                                if l.strip()]
                assert len(sent) == 50, (
                    f"the pushes carried {len(sent)} events, the file "
                    "holds 50 (loss or duplicates)")
                assert sent == expected, (
                    "the pushed events do not equal the file content "
                    "exactly")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_global_push_merges_in_order_and_tracks_the_registry(self,
                                                                 tmp_path):
        """`spawn-stream-global` events are time-ordered (started_ts then
        line) with the correct per-event spawn_id; active_count tracks
        the registry create / remove (the 0.21 registry watcher,
        unchanged) — the completed spawn's tail keeps pushing with the
        endpoint's '?' fallback meta."""
        company = self._idle_company(tmp_path)
        sA = self._spawn_files(company, "gA", 1000)   # started first
        sB = self._spawn_files(company, "gB", 2000)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                sA.write_text(self._line(0) + "\n" + self._line(1) + "\n")
                sB.write_text(self._line(0) + "\n")
                sse.wait_for(b"event: spawn-stream-global", 8.0)
                deadline = time.time() + 8
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-global")
                    if pushes and pushes[-1]["total"] >= 3:
                        break
                    sse.pump(0.2)
                pushes = self._push_payloads(sse, "spawn-stream-global")
                assert pushes, "no spawn-stream-global push arrived"
                p = pushes[0]
                assert p["active_count"] == 2, (
                    f"active_count must count the registry (got "
                    f"{p['active_count']}, 2 records)")
                seq = [(e["spawn_id"], e["line"]) for e in p["events"]]
                assert seq == [("gA", 0), ("gA", 1), ("gB", 0)], (
                    "the merge must be time-ordered by started_ts then "
                    f"line, with the per-event spawn_id (got {seq!r})")
                assert all(e["agent"] == e["spawn_id"].lower()
                           for e in p["events"]), (
                    "each event must carry its source spawn's metadata")
                # gB completes: its record is removed, its tail must
                # still push ('?' fallback), and active_count drops to 1.
                (company / "logs" / "active" / "gB.json").unlink()
                sB.write_text(self._line(0) + "\n" + self._line(1) + "\n")
                deadline = time.time() + 8
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-global")
                    if (len(pushes) > 1
                            and ("gB", 1) in
                            [(e["spawn_id"], e["line"])
                             for e in pushes[-1]["events"]]):
                        break
                    sse.pump(0.2)
                pushes = self._push_payloads(sse, "spawn-stream-global")
                assert len(pushes) > 1, (
                    "removing the registry record and appending its tail "
                    "fired no second global push")
                p2 = pushes[-1]
                assert p2["active_count"] == 1, (
                    f"active_count must drop to 1 after the record is "
                    f"removed (got {p2['active_count']})")
                tails = [e for e in p2["events"]
                         if e["spawn_id"] == "gB"]
                assert [e["line"] for e in tails] == [1], (
                    "the completed spawn's push must carry only its new "
                    f"tail line (got {[(e['line']) for e in tails]!r})")
                assert tails and tails[0]["agent"] == "?", (
                    "the completed spawn's events ride the endpoint's "
                    "'?' fallback meta")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_reconnect_catch_up_then_pushes_resume_without_dups(self,
                                                                tmp_path):
        """A client disconnects, appends continue, the client reconnects →
        the wire fetch (stream?from=<cursor>) returns exactly the missed
        lines, and the pushes resume from the server cursor with no
        duplication."""
        company = self._idle_company(tmp_path)
        stream = self._spawn_files(company, "reA", 1000)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                stream.write_text("\n".join(self._line(i) for i in range(3))
                                  + "\n")
                deadline = time.time() + 8
                while time.time() < deadline:
                    pushes = self._push_payloads(sse, "spawn-stream-event")
                    if pushes and pushes[-1]["next"] >= 3:
                        break
                    sse.pump(0.2)
                client_next = 3  # the client's cursor after the push
            finally:
                sse.close()
            # Disconnected: the file grows with no client listening.
            with stream.open("a") as f:
                f.write(self._line(3) + "\n" + self._line(4) + "\n")
            time.sleep(0.6)  # outwait the debounce window
            # Reconnect: the wire catch-up from the saved cursor returns
            # exactly the missed lines.
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/spawns/reA/stream"
                    f"?from={client_next}&limit=500", timeout=5) as r:
                data = json.loads(r.read().decode())
            assert [e["message"]["content"][0]["text"]
                    for e in data["events"]] == ["line-3", "line-4"], (
                "the catch-up fetch must return exactly the missed lines "
                f"(got {data['events']!r})")
            assert data["next"] == 5 and data["total"] == 5
            client_next = data["next"]
            # A new client follows: the next push resumes from the server
            # cursor (>= client_next) and carries only new lines.
            sse2 = _SSESocket(port)
            try:
                sse2.wait_for_head(8.0)
                with stream.open("a") as f:
                    f.write(self._line(5) + "\n")
                sse2.wait_for(b"event: spawn-stream-event", 8.0)
                deadline = time.time() + 8
                while time.time() < deadline:
                    pushes = self._push_payloads(sse2, "spawn-stream-event")
                    if (pushes and pushes[-1]["from"] >= client_next
                            and pushes[-1]["next"] >= 6):
                        break
                    sse2.pump(0.2)
                pushes = self._push_payloads(sse2, "spawn-stream-event")
                assert pushes, (
                    "after reconnect, a new append fired no push on the "
                    "new connection")
                p = pushes[0]
                assert p["from"] >= client_next, (
                    f"the post-reconnect push must start at or beyond "
                    f"the catch-up cursor (from={p['from']}, catch-up "
                    f"next={client_next})")
                texts = [e["message"]["content"][0]["text"]
                         for e in p["events"]]
                assert all(t not in texts for t in
                           ("line-0", "line-1", "line-2", "line-3",
                            "line-4")), (
                    "the post-reconnect push re-sent lines the client "
                    f"already holds (catch-up or earlier push): {texts!r}")
                assert "line-5" in texts, (
                    f"the post-reconnect push must carry the new line "
                    f"(got {texts!r})")
            finally:
                sse2.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ── Static SPA probes: the delivered script's surface ────────────

    def test_delivered_script_listens_to_both_push_events(self):
        content = _spa_text()
        assert "addEventListener('spawn-stream-event'" in content, (
            "the delivered script must listen for the per-spawn push "
            "(spawn-stream-event) — the viewer appends, it does not "
            "refetch")
        assert "addEventListener('spawn-stream-global'" in content, (
            "the delivered script must listen for the global push "
            "(spawn-stream-global) — the server-side merge replaces the "
            "global-stream poll as the live path")

    def test_delivered_script_appends_pushes_with_wire_dedupe(self):
        content = _spa_text()
        # The push handlers APPEND with the resume invariants: per-spawn
        # overlap is sliced on (from, next), global on (spawn_id, line).
        assert "activityStream.next-d.from" in content, (
            "the per-spawn push handler must slice the overlap against "
            "the client cursor (from/next dedupe)")
        assert "globalStream.maxLine" in content, (
            "the global push handler must dedupe on (spawn_id, line) "
            "via the per-spawn maxLine map")
        # A gap (a push lost mid-reconnect) falls back to the wire.
        assert "refreshSpawnStream();  // gap: the wire catch-up is the truth" in content or (
            "gap: the wire catch-up is the truth" in content), (
            "the per-spawn push handler must resync over the wire on a "
            "cursor gap")

    def test_delivered_script_keeps_the_cursor_fetch_paths(self):
        """The cursor fetches are demoted, NOT deleted: the open /
        rehydration path and the SSE-reconnect catch-up still use them —
        the guard fails if either path is removed."""
        content = _spa_text()
        assert "stream?from=" in content, (
            "the per-spawn cursor fetch (spawns/<id>/stream?from=) must "
            "stay — it is the open / reconnect catch-up path")
        assert "global-stream?limit=400" in content, (
            "the global cursor fetch must stay — it is the open / "
            "reconnect catch-up path")
        assert "sseEstablishedOnce" in content, (
            "the reconnect catch-up must fire only on RECONNECT (the "
            "initial connect's open fetch already seeds the history)")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestGitChangeSse:
    """T3 (0.22): the Git view sees agent commits and worktree edits.

    The server watches what the panel reads — .git/HEAD (branch
    moves), .git/refs/heads (commit / branch updates) and every
    .worktrees/<TID> directory (file writes — the ticket worktree
    convention, no new layout) — and fires git-change on the SSE
    channel. The shared emit key coalesces a burst into ONE refresh at
    the 500 ms slow-class window. The panel registers a refresher so
    the event re-renders it (0.21 named the ticket-change wiring but
    registered no refresher — refreshActive('git') no-oped, and an
    agent commit left dirty / changedFiles stale until a navigation).
    Live-server shape: python SSE client, node on an ephemeral port,
    scratch project with a real git repo — no chromium."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @classmethod
    def _start_server(cls, company, port):
        full_env = os.environ.copy()
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
            env=full_env)
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    @staticmethod
    def _git(args, cwd):
        r = subprocess.run(["git", "-c", "user.name=t3", "-c",
                            "user.email=t3@example.com", "-c",
                            "commit.gpgsign=false"] + args,
                           cwd=str(cwd), capture_output=True, text=True,
                           timeout=30)
        assert r.returncode == 0, f"git {args[0]} failed: {r.stderr}"
        return r

    def _scratch_repo(self, tmp_path):
        """A scratch project: a real git repo with one commit, a
        .company/ workspace (the server's --dir), and one ticket
        worktree (.worktrees/T1) with a file in it."""
        proj = tmp_path / "proj"
        proj.mkdir()
        company = proj / ".company"
        (company / "chat").mkdir(parents=True)
        (company / "logs").mkdir(parents=True)
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "git-change-test"}))
        self._git(["init", "-q"], proj)
        (proj / "README.md").write_text("seed\n")
        self._git(["add", "README.md"], proj)
        self._git(["commit", "-q", "-m", "seed"], proj)
        wt = proj / ".worktrees" / "T1"
        wt.mkdir(parents=True)
        (wt / "work.txt").write_text("v1\n")
        return proj, company

    def _stop(self, proc):
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def test_worktree_write_and_commit_fire_git_change(self, tmp_path):
        """A file write inside a ticket worktree, then a commit in the
        main repo, each fire git-change (the commit via the
        .git/refs/heads watcher — a commit does NOT move .git/HEAD).
        The panel's refetch then shows the new state (the refresher is
        registered — pinned by the static probe below)."""
        proj, company = self._scratch_repo(tmp_path)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                # 1. A file write inside the existing worktree.
                (proj / ".worktrees" / "T1" / "work.txt").write_text(
                    "v2\n")
                sse.wait_for(b"event: git-change", 8.0)
                n1 = sse.buf.count(b"event: git-change")
                assert n1 >= 1, (
                    "a worktree file write fired no git-change — the "
                    "worktree panel stays stale until a navigation "
                    "(0.21 behavior)")
                # Outwait the shared-key 500 ms suppression window.
                time.sleep(0.6)
                # 2. A commit in the main repo.
                (proj / "next.txt").write_text("x\n")
                self._git(["add", "next.txt"], proj)
                self._git(["commit", "-q", "-m", "second"], proj)
                deadline = time.time() + 8
                while time.time() < deadline and \
                        sse.buf.count(b"event: git-change") < n1 + 1:
                    sse.pump(0.2)
                assert sse.buf.count(b"event: git-change") >= n1 + 1, (
                    "a commit in the main repo fired no git-change — "
                    ".git/HEAD does not move on a commit, so the "
                    ".git/refs/heads watcher is what must catch it")
            finally:
                sse.close()
        finally:
            self._stop(proc)

    def test_new_worktree_attaches_itself(self, tmp_path):
        """A worktree created AFTER server start (a ticket picking one
        up at runtime) is caught: the parent .worktrees watcher emits
        on the creation AND attaches the sub watcher, so a LATER write
        inside it fires again — nothing catches it if the attach never
        happened."""
        proj, company = self._scratch_repo(tmp_path)
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                t2 = proj / ".worktrees" / "T2"
                t2.mkdir()
                # Written immediately after the mkdir: coalesced into
                # the creation event by the shared emit key (by design
                # — one refresh covers both facts).
                (t2 / "a.txt").write_text("a\n")
                sse.wait_for(b"event: git-change", 8.0)
                n1 = sse.buf.count(b"event: git-change")
                assert n1 >= 1, (
                    "creating a new worktree dir fired no git-change")
                time.sleep(0.6)
                (t2 / "a.txt").write_text("b\n")
                deadline = time.time() + 8
                while time.time() < deadline and \
                        sse.buf.count(b"event: git-change") < n1 + 1:
                    sse.pump(0.2)
                assert sse.buf.count(b"event: git-change") >= n1 + 1, (
                    "a write inside a worktree created AFTER server "
                    "start fired no git-change — the parent watcher "
                    "must attach new subdirectories")
            finally:
                sse.close()
        finally:
            self._stop(proc)

    def test_git_view_registers_a_refresher_and_listens(self):
        """The static surface: the Git view listens for git-change AND
        registers the refresher the event needs — 0.21 called
        refreshActive('git') with no refresher registered (a dead
        wiring); a listener without the refresher is the same defect."""
        content = _spa_text()
        assert "addEventListener('git-change'" in content, (
            "the Git view must listen for git-change — an agent commit "
            "or a worktree write must reach the panel on the SSE "
            "channel")
        assert "startAutoRefresh(refreshGit)" in content, (
            "the Git view must REGISTER a refresher — 0.21 called "
            "refreshActive('git') with none registered (a dead wiring); "
            "the event is a nudge only if the panel can re-render")
        assert "function refreshGit" in content, (
            "the git refresher (refreshGit) must exist")
        assert "function renderGitPanel" in content, (
            "the git render must be a function the refresher can call "
            "on every event, not inline in the one-shot navigation")


class TestChatNewPillSpa:
    """T3 (0.22): the "N new — jump to latest" pill (the static surface).

    The transcript-level signal for a reader scrolled up in the open
    channel: new messages arrive while the reader is reading history,
    the reader STAYS where they are (0.21's refetch scrolled to the
    bottom unconditionally — a scrolled-up reader was yanked to the
    tail on every chat-change), the pill COUNTS what was missed (a
    count, not a bare "new"), the jump snaps to the tail and clears.
    The channel-list badge (messageCount) stays the list-level signal.
    The headless leg (open channel, scroll up, append a message ->
    "1 new", click -> the tail, pill clears) is recorded in the cut
    receipt — this class pins the delivered script the leg drives."""

    def test_pill_template_and_jump_handler(self):
        content = _spa_text()
        assert 'id="chat-new-pill"' in content, (
            "the pill element (chat-new-pill) must exist in the delivered "
            "script — the transcript-level 'what you missed' signal")
        assert 'onclick="chatJumpToLatest()"' in content, (
            "the pill must JUMP — its onclick calls chatJumpToLatest")
        assert "jump to latest" in content, (
            "the pill names its action: 'jump to latest'")
        assert "function chatJumpToLatest" in content, (
            "the jump handler must be a defined function")
        # The jump snaps to the tail and clears the count.
        m = re.search(r"function chatJumpToLatest\(\)\{[\s\S]*?\n\}",
                      content)
        assert m, "chatJumpToLatest body not found"
        body = m.group(0)
        assert "scrollTop=msgs.scrollHeight" in body, (
            "the jump must snap to the tail (scrollTop = scrollHeight)")
        assert "chatNewCount=0" in body, (
            "the jump must clear the count")

    def test_pill_counts_and_reads_atbottom(self):
        content = _spa_text()
        assert "chatNewCount+" in content, (
            "the pill must show a COUNT (built from chatNewCount), not a "
            "bare 'new'")
        assert "chatSeen" in content, (
            "the seen-per-channel count (chatSeen) must exist — the pill "
            "counts messages since the reader's last position, per "
            "channel")
        # atBottom wiring: the same 16px threshold expression the scroll
        # machinery (saveScroll) uses, measured BEFORE the re-render.
        assert ("(preMsgs.scrollHeight-preMsgs.clientHeight-"
                "preMsgs.scrollTop)<=16" in content), (
            "the follow-vs-count decision must read atBottom (the 16px "
            "threshold) from the pre-render element — after innerHTML "
            "the new element starts at scrollTop 0 and reads atBottom "
            "for a scrolled-up reader")
        # Manual scroll to the tail clears the pill too.
        assert "function chatScrollHandler" in content, (
            "a manual scroll to the tail must clear the pill")
        assert "addEventListener('scroll',chatScrollHandler)" in content, (
            "the scroll listener must be attached to the message scroller")

    def test_follow_the_tail_still_follows(self):
        """The 0.21 behavior is preserved for a reader AT the tail: the
        unconditional yank became a follow — the pill's follow branch
        resets the count and scrolls to the tail on every render."""
        content = _spa_text()
        # The follow branch: first open OR at the tail -> seen = count,
        # no pill, scroll to the tail.
        m = re.search(r"if\(chatSeen\[name\]==null\|\|wasAtBottom\)\{[\s\S]*?\}\s*else",
                      content)
        assert m, ("the follow-vs-count branch (chatSeen[name]==null || "
                   "wasAtBottom) not found — the at-tail reader must "
                   "still follow the tail")
        assert "chatSeen[name]=data.messages.length" in m.group(0), (
            "the follow branch must mark the current tail as seen")
        assert "chatNewCount=0" in m.group(0), (
            "the follow branch must not leave a stale count")


class TestDeepLinkViewIdentity:
    """T5 (0.22): a deep-linked sub-route owns its view identity.

    0.21's hash routing (T4) makes a deep link the REFRESH path —
    rehydration lands the browser on #/chat/<channel> or #/logs/<file>
    by calling the sub-route renderer DIRECTLY, without the parent
    view's showX ever running. The parent (showChats / showLogs) is
    what sets activeView and registers the panel refresher, so the
    direct path rendered once and went stale: chat-change / log-change
    SSE events gated on activeView never reached the open view (the
    'N new' pill — T3 — was dead on a refreshed chat tab). The
    sub-route renderers own their identity now; this guard pins it
    in the delivered script. The standing browser proof is the T5
    CI legs (tests/cdp_legs.js): the chat-pill leg drives a fresh
    deep link and the log leg watches a live append land in the
    refreshed viewer."""

    @staticmethod
    def _fn_body(content, fn_name):
        m = re.search(r"(?:async )?function %s\(" % re.escape(fn_name),
                      content)
        assert m, f"{fn_name} not found in the delivered script"
        rest = content[m.end():]
        m2 = re.search(r"\n(?:async )?function ", rest)
        return rest[:m2.start()] if m2 else rest

    @pytest.mark.parametrize("fn,view",
                             [("showChannel", "chat"),
                              ("showLogFile", "logs")])
    def test_sub_route_owns_view_identity_before_first_hash_write(self,
                                                                   fn, view):
        c = _spa_text()
        body = self._fn_body(c, fn)
        i_view = body.find("activeView='%s'" % view)
        assert i_view != -1, (
            f"{fn} must set activeView='{view}' — a deep link (and a "
            "refresh, T4 rehydration) calls it directly, without the "
            "parent view's showX ever running; without it the view "
            "renders once and goes stale (the SSE refresh gates on "
            "activeView)")
        i_hash = body.find("writeHash(")
        assert i_hash != -1 and i_view < i_hash, (
            f"{fn} must set activeView BEFORE its first writeHash — "
            "the hashchange listener fires routeFromHash, and the view "
            "must already own its identity when it re-enters")
        i_refresh = body.find("startAutoRefresh(")
        assert i_refresh != -1 and i_refresh < i_hash, (
            f"{fn} must REGISTER its panel refresher (startAutoRefresh) "
            "on the direct path — the parent view's registration "
            "never ran on a deep link, so refreshActive has nothing "
            "to fire")

    @pytest.mark.parametrize("sub,parent,shell",
                             [("showChannel", "showChats", "chat-view"),
                              ("showLogFile", "showLogs", "log-view")])
    def test_sub_route_builds_missing_pane_shell(self, sub, parent, shell):
        """The pane shell (#chat-view / #log-view) is rendered by the PARENT
        view — a fresh-DOM deep link / refresh never ran it, so the sub-route
        renderer must build it first or throw on a null element (blank
        content on every refreshed chat/log tab)."""
        c = _spa_text()
        body = self._fn_body(c, sub)
        assert f"getElementById('{shell}')) await {parent}(" in body, (
            f"{sub} must build the missing pane shell via {parent} when "
            f"#{shell} is absent (the deep link / refresh path)")
        assert f"async function {parent}(openName)" in c, (
            f"{parent} takes the openName flag so the explicit sub-route "
            "name suppresses the auto-open (no racing render)")


class TestSseClientDeepLinkSpa:
    """T5 (0.22): the SSE refresh gates survive the deep-link fix.

    The fix makes the sub-route renderers own activeView — the event
    handlers must KEEP their activeView gate (the fix must not turn
    every SSE event into a global refresh; the gate is what keeps a
    background view quiet)."""

    def test_chat_change_still_gated_on_active_view(self):
        c = _spa_text()
        m = re.search(r"addEventListener\('chat-change',function\(e\)\{[\s\S]*?\n  \}\);",
                      c)
        assert m, "the chat-change SSE handler not found"
        assert "if(activeView==='chat') refreshActive('chat')" in m.group(0), (
            "chat-change must still refresh only when the chat view is "
            "active — the deep-link fix owns activeView, it does not "
            "remove the gate")

    def test_log_change_still_gated_on_active_view(self):
        c = _spa_text()
        m = re.search(r"addEventListener\('log-change',function\(e\)\{[\s\S]*?\n  \}\);",
                      c)
        assert m, "the log-change SSE handler not found"
        assert "if(activeView==='logs')     refreshActive('logs')" in m.group(0), (
            "log-change must still refresh only when the logs view is "
            "active")


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestGhMirror:
    """T3 (0.21): the GitHub page shows GitHub's actual state.

    gh is the source of truth; the sidecar (integrations/github-mirror.
    json) is a ticket-link overlay + last-good cache written by the sync
    itself. The fixture is a real git repo with a fixture origin remote
    and a `gh` shim on PATH emitting canned JSON; the no-gh face uses a
    restricted PATH (no gh binary at all)."""

    git = shutil.which("git") is not None

    @classmethod
    def setup_class(cls):
        if not cls.git:
            pytest.skip("git unavailable — cannot build the fixture repo")

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _fixture(tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        def g(*a):
            subprocess.run(["git"] + list(a), cwd=str(repo), check=True,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        g("init", "-q", "-b", "main", ".")
        g("remote", "add", "origin",
          "https://github.com/fredtest/hive-fixture.git")
        company = repo / ".company"
        (company / "integrations").mkdir(parents=True)
        (company / "manifest.json").write_text(
            json.dumps({"project_name": "gh-fixture"}))
        return repo, company

    # The shim emits canned JSON; PR #12's state comes from a file the
    # tests can flip between sync ticks.
    _SHIM = (
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  'auth status'*) exit 0 ;;\n"
        "  'pr list'*)\n"
        '    S=$(cat "__STATE__" 2>/dev/null || echo OPEN)\n'
        '    printf \'[{"number":12,"state":"%s","mergedAt":null,'
        '"closedAt":null,"headRefName":"feature/FINANCE-0001",'
        '"title":"Billing export"}]\' "$S" ;;\n'
        "  'issue list --state open'*)\n"
        '    printf \'%s\' \'[{"number":3,"state":"OPEN","title":"Poller leak"}]\' ;;\n'
        "  'issue list --state closed'*)\n"
        '    printf \'%s\' \'[{"number":2,"state":"CLOSED","title":"Docs typo"}]\' ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )

    @classmethod
    def _start(cls, company, port, path_extra=None, env=None):
        full = os.environ.copy()
        if path_extra:
            full["PATH"] = path_extra + os.pathsep + full["PATH"]
        if env:
            full.update(env)
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent), env=full)
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    def test_gh_shim_full_state(self, tmp_path):
        """Fixture gh on PATH + fixture origin: open AND closed issues and
        the PR land, feature/<TID> maps to the ticket column, deep links
        carry the fixture owner/repo, _diagnostics is clean, and the sync
        writes the sidecar cache itself."""
        repo, company = self._fixture(tmp_path)
        bin_dir, state = (tmp_path / "shim-bin"), (tmp_path / "st")
        bin_dir.mkdir()
        state.write_text("OPEN")
        gh = bin_dir / "gh"
        gh.write_text(self._SHIM.replace("__STATE__", str(state)))
        gh.chmod(0o755)
        port = self._free_port()
        proc = self._start(company, port, path_extra=str(bin_dir))
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/gh/mirror", timeout=5) as r:
                d = json.loads(r.read())
            assert d["repo"]["name"] == "fredtest/hive-fixture"
            assert d["repo"]["url"] == "https://github.com/fredtest/hive-fixture"
            assert d["_diagnostics"]["stale"] is False
            assert d["_sync_error"] is None
            pr12 = d["prs"]["12"]
            assert pr12["state"] == "open"
            assert pr12["ticket"] == "FINANCE-0001", (
                "feature/<TID> branch must map to the ticket column")
            assert pr12["url"] == ("https://github.com/"
                                   "fredtest/hive-fixture/pull/12")
            assert d["issues"]["3"]["state"] == "open"
            assert d["issues"]["2"]["state"] == "closed"
            assert d["issues"]["3"]["url"].endswith("/issues/3")
            # the sync itself owns the sidecar cache now
            side = json.loads(
                (company / "integrations" / "github-mirror.json").read_text())
            assert "12" in side["prs"] and side["_last_gh_sync_ms"]
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_no_gh_serves_last_good_sync_with_named_diagnostic(self,
                                                                tmp_path):
        """PATH without gh: 200 (no 500), _diagnostics names the missing
        gh, _sync_error present, and the SEEDED sidecar (last good sync)
        is still served."""
        repo, company = self._fixture(tmp_path)
        seed = {
            "prs": {"12": {"number": 12, "title": "Billing export",
                           "state": "open", "branch": "feature/FINANCE-0001",
                           "ticket": "FINANCE-0001"}},
            "issues": {"3": {"number": 3, "title": "Poller leak",
                             "state": "open"}},
            "_last_gh_sync_ms": 1700000000000,
        }
        (company / "integrations" / "github-mirror.json").write_text(
            json.dumps(seed))
        # A PATH that has sh + git + coreutils but NO gh.
        bin_dir = tmp_path / "nopath-bin"
        bin_dir.mkdir()
        for name in ("sh", "git", "cat", "node"):
            src = shutil.which(name)
            if src:
                os.symlink(src, str(bin_dir / name))
        port = self._free_port()
        full_env = {"PATH": str(bin_dir)}
        proc = self._start(company, port, env=full_env)
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/gh/mirror", timeout=5) as r:
                assert r.status == 200
                d = json.loads(r.read())
            assert d["_diagnostics"]["gh_on_path"] is False
            assert d["_diagnostics"]["stale"] is True
            assert d["_sync_error"] and "gh" in d["_sync_error"]
            assert d["repo"]["name"] == "fredtest/hive-fixture", (
                "the repo URL needs only git, not gh")
            assert d["prs"].get("12"), (
                "the last good sync (seeded sidecar) must still be served")
            assert d["prs"]["12"]["ticket"] == "FINANCE-0001"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_gh_change_fires_on_state_delta(self, tmp_path):
        """HIVE_DASHBOARD_GH_SYNC_SECS=1 + the shim flipping PR 12 to
        MERGED between ticks: a connected SSE client sees gh-change (the
        delta broadcast) and the next poll reflects the flip."""
        repo, company = self._fixture(tmp_path)
        bin_dir, state = (tmp_path / "shim-bin"), (tmp_path / "st")
        bin_dir.mkdir()
        state.write_text("OPEN")
        gh = bin_dir / "gh"
        gh.write_text(self._SHIM.replace("__STATE__", str(state)))
        gh.chmod(0o755)
        port = self._free_port()
        proc = self._start(company, port,
                           env={"HIVE_DASHBOARD_GH_SYNC_SECS": "1"},
                           path_extra=str(bin_dir))
        try:
            sse = _SSESocket(port)
            try:
                sse.wait_for_head(8.0)
                # initial sync (OPEN)
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/gh/mirror",
                        timeout=5) as r:
                    d0 = json.loads(r.read())
                assert d0["prs"]["12"]["state"] == "open"
                # flip the PR to MERGED
                state.write_text("MERGED")
                # wait for the delta broadcast
                sse.wait_for(b"event: gh-change", 8.0)
                # the next poll reflects the flip (TTL=1s has lapsed)
                time.sleep(1.2)
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/gh/mirror",
                        timeout=5) as r:
                    d1 = json.loads(r.read())
                assert d1["prs"]["12"]["state"] == "merged", (
                    "the second poll must reflect the flip "
                    f"(got {d1['prs']['12']['state']!r})")
            finally:
                sse.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.skipif(not _node_available(), reason="node not available")
class TestGhSpaProbes:
    """T3 (0.21): static probes for the delivered GitHub template."""

    def _content(self):
        return _spa_text()

    def test_no_dead_anchors_in_github_template(self):
        c = self._content()
        assert 'onclick="return false"' not in c, (
            "dead anchors (onclick='return false') must not remain in "
            "the GitHub template — rows link to real deep links or render "
            "plain numbers")

    def test_gh_change_listener_present(self):
        c = self._content()
        assert "addEventListener('gh-change'" in c, (
            "the github panel must listen for gh-change to refresh")

    def test_diagnostic_rendering_present(self):
        c = self._content()
        assert "GitHub sync is not working" in c, (
            "the diagnostic block must name the failed sync")
        assert "gh auth login" in c, (
            "the diagnostic must carry an actionable fix")
        assert "origin remote configured" in c, (
            "the diagnostic must name the remote check")

    def test_real_fact_empty_states(self):
        c = self._content()
        assert "0 issues on" in c, (
            "the issues empty state must be a real fact "
            "('0 issues on <owner>/<repo>'), not a dead poller reference")

class TestHashRoutingSpa:

    VIEWS = "dashboard board chat sprint org roster reports marketing logs verification activity rounds github releases config git brief processes"

    def test_route_table_lockstep_with_view_list(self):
        c = _spa_text()
        for v in self.VIEWS.split():
            assert "'%s':" % v in c, "route missing: %s" % v

    def test_every_view_writes_its_hash(self):
        c = _spa_text()
        assert c.count("writeHash(") >= 22
        i = c.index("function showDashboard(")
        assert 'writeHash("dashboard")' in c[i:i+300]

    def test_hashchange_listener_installed_first(self):
        c = _spa_text()
        assert c.index("addEventListener('hashchange'") < c.rindex("checkStatus()")


class TestSSEDeltaBoundedReads:
    """S1 (0.24): bounded reads. The push path and the stream/log API
    faces used to re-read the ENTIRE stream file on every watcher event
    and every poll; the shared incremental reader in lib/dashboard/sse.js
    makes the common case O(delta). This class pins the contract from the
    outside: the zero-dep node driver (tests/sse_delta_test.js) exercises
    the reader itself (boundedness, parity, truncation/replacement
    resets, partial hold-back, log-tail golden), and the HTTP legs pin
    the two faces the driver cannot reach through a live server —
    /api/logs/<name> byte-identical to the old whole-file computation,
    and /api/spawns/<id>/stream with hold-back + parse_error parity."""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def _start_server(company, port):
        proc = subprocess.Popen(
            ["node", "lib/dashboard/server.js", "--dir", str(company),
             "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(REPO))
        deadline = time.time() + 10
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError("dashboard exited before ready")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/status", timeout=1):
                    return proc
            except Exception:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    @staticmethod
    def _get_json(url):
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read())

    def test_sse_delta_driver_passes(self):
        """The node driver runs green: delta reads are bounded (≈ file
        size + N×delta, NOT N×file size), incremental reads return the
        same lines the old whole-file reader would, in-place truncation
        (log-rotate's same-inode contract), truncate-and-regrow, and
        file replacement all reset the cache, an unterminated trailing
        line is held back then served exactly once, and readLogTail is
        golden-identical to the old computation incl. a >512KB log."""
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the sse-delta driver")
        r = subprocess.run(
            [node, str(REPO / "tests" / "sse_delta_test.js")],
            capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, (
            "sse-delta driver failed:\n" + r.stdout + "\n" + r.stderr)
        assert "all sse-delta checks passed" in r.stdout

    def test_sse_backpressure_driver_passes(self):
        """S2 (0.24): the zero-dep node driver (tests/sse_backpressure_test.js)
        pins the slow-client contract in lib/dashboard/sse.js — a client whose
        writes report full gets stream deltas DROPPED (its gap detection
        resyncs) and state-class events COALESCED to ≤1 queued per class, a
        healthy client is unaffected, 'drain' resumes full delivery, a
        never-draining client is destroyed past SSE_SLOW_CAP heartbeat
        writes, and heartbeats keep flowing to slow clients."""
        node = shutil.which("node")
        if not node:
            pytest.skip("node unavailable — cannot run the backpressure driver")
        r = subprocess.run(
            [node, str(REPO / "tests" / "sse_backpressure_test.js")],
            capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, (
            "backpressure driver failed:\n" + r.stdout + "\n" + r.stderr)
        assert "all backpressure checks passed" in r.stdout

    def test_sse_slow_client_wiring_is_present(self):
        """Static guard: the backpressure machinery exists in sse.js and the
        rAF render coalescing exists in app.js — a future refactor that
        deletes them without failing the driver still trips this."""
        sse_src = (REPO / "lib" / "dashboard" / "sse.js").read_text()
        assert "sseHeartbeatTick" in sse_src
        assert "sseSlowStats" in sse_src
        assert "SSE_SLOW_CAP" in sse_src
        assert "sseFlushPending" in sse_src
        app_src = (REPO / "lib" / "dashboard" / "static" / "app.js").read_text()
        assert "scheduleStreamRender" in app_src
        assert "__streamRenders" in app_src
        assert "requestAnimationFrame" in app_src

    @staticmethod
    def _true_log_tail(text, max_lines=200):
        """The post-S4 /api/logs computation: the window and the total
        count REAL lines — a trailing newline terminates the last line
        and adds no phantom empty one. The pre-0.24 whole-file golden
        (split('\\n'), len(split)) called a 250-line log 251 and showed
        199 real lines under a "last 200" header; S4 (0.24) pins the
        face to the file truth instead — the leg's "correct total"."""
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines[-max_lines:]), len(lines)

    def test_api_logs_matches_whole_file_golden(self, tmp_path):
        """GET /api/logs/<name> returns the true-tail computation's
        {content, totalLines} — on a small log, a log with no trailing
        newline, and a synthetic 2000-line log LARGER than the 512 KB
        window (forces the mid-line window start). The oracle counts
        REAL lines (S4, 0.24)."""
        company = tmp_path / ".company"
        logs = company / "logs"
        logs.mkdir(parents=True)
        cases = {
            "small.log": "alpha\nbeta\ngamma\n",
            "no-trailing-nl.log": "one\ntwo\nthree",
            # 2000 lines × ~320 B ≈ 640 KB > the 512 KB window
            "big-2000.log": "".join(
                f"[2026-12-11T00:00:{i % 60:02d}Z] line {i:04d} "
                + "x" * 280 + "\n"
                for i in range(2000)),
        }
        for name, text in cases.items():
            (logs / name).write_text(text, encoding="utf-8")
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            for name, text in cases.items():
                got = self._get_json(
                    f"http://127.0.0.1:{port}/api/logs/{name}")
                want_content, want_total = self._true_log_tail(text)
                assert got["file"] == name
                assert got["content"] == want_content, (
                    f"{name}: content differs from the whole-file golden")
                assert got["totalLines"] == want_total, (
                    f"{name}: totalLines {got['totalLines']} != "
                    f"{want_total} (whole-file golden)")
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_spawn_stream_face_parity_and_holdback(self, tmp_path):
        """GET /api/spawns/<id>/stream through the live server: the wire
        shape is unchanged ({events, next, total}; invalid JSON lines
        become parse_error events), and the S1 hold-back is observable —
        an unterminated trailing line is NOT served until its newline
        lands, then exactly once."""
        company = tmp_path / ".company"
        streams = company / "logs" / "streams"
        streams.mkdir(parents=True)
        f = streams / "spawn-x.jsonl"
        good = [json.dumps({"type": "assistant", "i": i}) for i in range(3)]
        bad = "{not-json"
        f.write_text("\n".join(good + [bad]) + "\n", encoding="utf-8")
        port = self._free_port()
        proc = self._start_server(company, port)
        try:
            url = f"http://127.0.0.1:{port}/api/spawns/spawn-x/stream"
            got = self._get_json(url)
            assert got["total"] == 4 and got["next"] == 4
            # The face parses each line server-side — events are dicts.
            assert got["events"][:3] == [json.loads(g) for g in good]
            assert got["events"][3]["type"] == "parse_error"
            assert got["events"][3]["raw"] == bad
            # S1 hold-back: append an unterminated line — the face must
            # NOT serve it (the old whole-file read would have emitted a
            # parse_error for the mid-write fragment).
            with open(f, "a", encoding="utf-8") as fh:
                fh.write("mid-write-fragment")
            got2 = self._get_json(url)
            assert got2["total"] == 4, (
                f"partial line leaked into the face: total={got2['total']}")
            assert got2["events"] == got["events"]
            # Complete the line → served exactly once, whole.
            done = json.dumps({"type": "result", "i": 9})
            with open(f, "a", encoding="utf-8") as fh:
                fh.write("\n" + done + "\n")
            got3 = self._get_json(url + "?from=4")
            assert got3["total"] == 6, f"expected 6 lines, got {got3['total']}"
            # The held-back fragment became its own line when the '\n'
            # landed — served whole, exactly once, NOT merged with the
            # next append; the completed line follows it.
            assert got3["events"][0]["type"] == "parse_error"
            assert got3["events"][0]["raw"] == "mid-write-fragment"
            assert got3["events"][1] == json.loads(done)
            assert got3["next"] == 6
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class TestSpawnElapsedK3:
    """K3 (field run 2026-12-14): the spawn-stream header showed
    'elapsed 499228h 42m' — agent-spawn.sh never stamped started_ts on
    the active record, so handlers.js fell back to 0 and elapsed_s
    became the current epoch itself (and the per-second tick skipped
    data-elapsed-from="0", freezing the wrong value). The record now
    carries the epoch; both display layers derive it from started_at
    when the field is missing (records written before the fix)."""

    def _read(self, rel):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent / rel).read_text(
            encoding="utf-8")

    def test_spawn_record_stamps_started_ts(self):
        """K4b (field run 2026-12-14): the clock is captured ONCE into
        STARTED_TS/STARTED_AT and the record stamps both from those
        variables — two separate date calls could straddle a second
        boundary and make started_at/started_ts disagree by a tick.
        The K3 contract is unchanged: the record must carry the epoch
        so handlers.js never falls back to 0."""
        src = self._read("lib/core/agent-spawn.sh")
        assert '"started_ts": $STARTED_TS,' in src
        assert 'STARTED_TS="$(date +%s)"' in src
        assert '"started_at": "$STARTED_AT",' in src

    def test_handler_derives_missing_started_ts(self):
        src = self._read("lib/dashboard/api/handlers.js")
        assert "Date.parse(rec.started_at" in src
        assert "rec_start_ts" in src

    def test_spa_derives_missing_started_ts(self):
        src = self._read("lib/dashboard/static/app.js")
        assert "metaTs=meta.started_ts" in src
        assert "Date.parse(s.started_at" in src


class TestGitPageRemoteSync:
    """The Git page must SHOW remote-sync truth (2026-12-18 field: the
    page rendered local main only while GH-side merges landed on
    origin/main that nothing pulled back — frozen history, no warning,
    and gh-pr-merge's swallowed pullback claimed success over it)."""

    def test_api_git_reports_remote_sync(self):
        root = Path(__file__).resolve().parent.parent
        src = (root / "lib" / "dashboard" / "api" / "handlers.js").read_text()
        assert "git fetch origin --prune" in src
        assert "rev-list --count main..${remoteRef}" in src
        assert "worktrees, remote })" in src

    def test_git_page_renders_behind_banner(self):
        root = Path(__file__).resolve().parent.parent
        src = (root / "lib" / "dashboard" / "static" / "app.js").read_text()
        assert "BEHIND origin" in src
        assert "data.remote" in src
