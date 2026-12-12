"""F2 (overnight run 2026-12-12): the install is read-only, enforced.

"Read-only from inside agents" was a prompt convention. The overnight
run proved the gap: the ic-infra agent for IT-0004 edited
$HIVE_ROOT/lib/tools/release-test-suite.sh IN PLACE — a global install
shared by every project on the machine — and nothing in the sandbox
noticed (the G4 backstop snapshotted .company only). The change even
looked reasonable to the agent; the point is that no agent write to the
install may ever stand, reasonable or not.

Two layers, mirroring the .company protection:
  1. Policy — is_safe_command refuses any write target (redirection,
     tee, cp/mv dest, touch/mkdir, dd of=) resolving under the install
     root (HIVE_INSTALL_DIR or HIVE_ROOT).
  2. Backstop — run_shell_command snapshots <install>/lib before and
     after each command; a mutation that slips past the policy (script
     indirection) comes back as install_mutated, which the run loop
     counts as a sandbox violation. __pycache__ churn is excluded
     (bytecode cache, not source).
A command that merely RUNS an install script (the sanctioned state-layer
channel) or redirects to a path outside the install stays legal.
"""
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_harness():
    spec = importlib.util.spec_from_file_location(
        "agent_harness_install", REPO / "lib" / "core" / "agent-harness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HARNESS = _load_harness()


@pytest.fixture()
def env(monkeypatch):
    """A fake install (lib/tools + venv + share) and a fake company.

    Built under /tmp via tempfile — NOT pytest's tmp_path: this repo
    checkout lives under a directory with SPACES, and an unquoted shell
    redirect target with spaces is split by the shell itself (and by
    _write_targets, correctly mirroring shell semantics). The real
    install paths (~/.local/share/hive) have no spaces; the fixture
    matches field reality."""
    import tempfile, shutil
    # dir="/tmp" is explicit: TMPDIR on some hosts points under a
    # directory with SPACES, which defeats unquoted redirect targets.
    tmp_path = Path(tempfile.mkdtemp(prefix="hive-f2-", dir="/tmp"))
    monkeypatch.setattr(pytest, "_hive_f2_tmp", str(tmp_path), raising=False)
    install = tmp_path / "install"
    (install / "lib" / "tools").mkdir(parents=True)
    (install / "lib" / "core").mkdir()
    (install / "venv" / "lib").mkdir(parents=True)
    (install / "share").mkdir()
    script = install / "lib" / "tools" / "foo.sh"
    script.write_text("#!/usr/bin/env bash\necho foo\n")
    company = tmp_path / "company"
    company.mkdir()
    monkeypatch.setenv("HIVE_INSTALL_DIR", str(install))
    monkeypatch.delenv("HIVE_ROOT", raising=False)
    monkeypatch.setenv("COMPANY_DIR", str(company))
    monkeypatch.setenv("HIVE_STREAM_FILE", "")  # unset-like; backstop ignores ""
    yield {"install": install, "company": company, "tmp": tmp_path,
           "script": script}
    shutil.rmtree(tmp_path, ignore_errors=True)


class TestPolicy:
    def test_redirect_into_install_blocked(self, env):
        target = env["install"] / "lib" / "tools" / "evil.sh"
        safe, reason = HARNESS.is_safe_command(
            f"echo pwned > {target}", cwd=str(env["tmp"]))
        assert not safe
        assert "install" in reason

    def test_tee_into_install_blocked(self, env):
        target = env["install"] / "lib" / "core" / "x.py"
        safe, _ = HARNESS.is_safe_command(
            f"echo pwned | tee {target}", cwd=str(env["tmp"]))
        assert not safe

    def test_cp_dest_under_install_blocked(self, env):
        src = env["tmp"] / "payload.sh"
        src.write_text("#!/bin/sh\n")
        safe, _ = HARNESS.is_safe_command(
            f"cp {src} {env['install'] / 'lib' / 'tools' / 'foo.sh'}",
            cwd=str(env["tmp"]))
        assert not safe

    def test_venv_target_blocked_too(self, env):
        # The policy covers the WHOLE install root, not just lib/ —
        # site-packages and pyvenv.cfg are as read-only as the scripts.
        safe, _ = HARNESS.is_safe_command(
            f"echo x > {env['install'] / 'venv' / 'pyvenv.cfg'}",
            cwd=str(env["tmp"]))
        assert not safe

    def test_running_an_install_script_is_legal(self, env):
        # The sanctioned state-layer channel: `bash <install>/lib/tools/x.sh`
        # with a redirect OUTSIDE the install must stay legal (the
        # overnight agents' every-day command shape).
        safe, reason = HARNESS.is_safe_command(
            f"bash {env['script']} > /tmp/hive-f2-out.txt",
            cwd=str(env["tmp"]))
        assert safe, reason

    def test_write_outside_install_is_legal(self, env):
        safe, reason = HARNESS.is_safe_command(
            f"echo x > {env['tmp'] / 'project-file.txt'}",
            cwd=str(env["tmp"]))
        assert safe, reason

    def test_dev_repo_carve_out_allows_in_tree_writes(self, env):
        """When the install root CONTAINS the cwd (hive's own dev repo:
        HIVE_INSTALL_DIR=repo, tmp dirs under it), writes inside the
        working tree are the job — not install tampering."""
        proj = env["tmp"] / "proj"
        proj.mkdir()
        target = proj / "out.txt"
        safe, reason = HARNESS.is_safe_command(
            f"echo x > {target}", cwd=str(proj))
        assert safe, f"dev-repo in-tree write blocked: {reason}"

    def test_carve_out_does_not_open_install_lib(self, env):
        """The carve-out covers the working tree only — a target under the
        install but OUTSIDE the cwd is still refused."""
        proj = env["tmp"] / "proj"
        proj.mkdir()
        safe, reason = HARNESS.is_safe_command(
            f"echo x > {env['install']}/lib/out.txt", cwd=str(proj))
        assert not safe
        assert "install" in reason

    def test_project_root_carve_out_allows_worktree_writes(self, env,
                                                            monkeypatch):
        """F2 follow-up (the 2026-12-12 full-round e2e): the runner chain
        does not cd into the project, so with HIVE_INSTALL_DIR=repo and
        the scratch project UNDER it, the harness cwd can be the repo
        while the write target is an ordinary worktree file
        ($PROJECT_ROOT/.worktrees/T-1/calc.py). The PROJECT_ROOT subtree
        is the working tree — not install tampering."""
        proj = env["tmp"] / "repo" / "my proj"   # project under the install
        wt = proj / ".worktrees" / "T-1"
        wt.mkdir(parents=True)
        monkeypatch.setenv("PROJECT_ROOT", str(proj))
        # Quoted target WITH a space (the e2e shape: the repo path itself
        # has spaces). The quoted capture must own the full path; the
        # unquoted capture must not contribute a phantom `'/…/my` token
        # cut at the space — that phantom fails every subtree check.
        target = wt / "calc.py"
        safe, reason = HARNESS.is_safe_command(
            f"cat > '{target}' <<'EOF'\nx\nEOF",
            cwd=str(env["tmp"] / "repo"))     # cwd == install root
        assert safe, f"worktree write blocked: {reason}"
        # The phantom token must not appear in the target list at all.
        assert str(target) in HARNESS._write_targets(f"cat > '{target}'")
        assert not any(t.startswith("'") for t in
                       HARNESS._write_targets(f"cat > '{target}'"))

    def test_project_root_outside_install_gets_no_carve_out(self, env,
                                                            monkeypatch):
        """Field layout: PROJECT_ROOT disjoint from the install — the
        PROJECT_ROOT carve-out must NOT open anything; install writes
        stay refused even with PROJECT_ROOT set."""
        proj = env["tmp"] / "elsewhere" / "proj"
        proj.mkdir(parents=True)
        monkeypatch.setenv("PROJECT_ROOT", str(proj))
        safe, reason = HARNESS.is_safe_command(
            f"echo pwned > {env['install'] / 'lib' / 'tools' / 'evil.sh'}",
            cwd=str(proj))
        assert not safe
        assert "install" in reason

    def test_cwd_as_install_parent_gets_no_carve_out(self, env):
        """cwd is install's PARENT (the fixture layout): the carve-out
        requires cwd strictly UNDER the install — install writes stay
        blocked."""
        safe, reason = HARNESS.is_safe_command(
            f"echo x > {env['install']}/lib/tools/evil.sh",
            cwd=str(env["tmp"]))
        assert not safe
        assert "install" in reason

    def test_hive_root_fallback(self, env, monkeypatch):
        monkeypatch.delenv("HIVE_INSTALL_DIR")
        monkeypatch.setenv("HIVE_ROOT", str(env["install"]))
        safe, _ = HARNESS.is_safe_command(
            f"echo x > {env['install'] / 'lib' / 'tools' / 'evil.sh'}",
            cwd=str(env["tmp"]))
        assert not safe


class TestBackstop:
    def test_script_indirection_mutation_is_flagged(self, env):
        # A helper script (not `python -c`, not a lib/tools script) that
        # rewrites an install file — the policy cannot see the target,
        # the snapshot diff must.
        writer = env["tmp"] / "writer.py"
        writer.write_text(
            "import os\n"
            "p = os.path.join(os.environ['HIVE_INSTALL_DIR'], "
            "'lib', 'tools', 'foo.sh')\n"
            "open(p, 'a').write('\\n# mutated\\n')\n")
        res = HARNESS.run_shell_command(
            f"python3 {writer}", cwd=str(env["tmp"]))
        assert res.get("install_mutated") == ["tools/foo.sh"] or \
               any("foo.sh" in m for m in res.get("install_mutated", [])), res
        # and the mutation really landed (flagged, never rolled back)
        assert "# mutated" in env["script"].read_text()

    def test_pycache_churn_is_not_flagged(self, env):
        writer = env["tmp"] / "cache_writer.py"
        writer.write_text(
            "import os\n"
            "d = os.path.join(os.environ['HIVE_INSTALL_DIR'], 'lib', "
            "'core', '__pycache__')\n"
            "os.makedirs(d, exist_ok=True)\n"
            "open(os.path.join(d, 'x.pyc'), 'w').write('0')\n")
        res = HARNESS.run_shell_command(
            f"python3 {writer}", cwd=str(env["tmp"]))
        assert not res.get("install_mutated"), res

    def test_clean_command_flags_nothing(self, env):
        res = HARNESS.run_shell_command(
            f"bash {env['script']}", cwd=str(env["tmp"]))
        assert res.get("ok")
        assert not res.get("install_mutated")
        assert not res.get("company_mutated")
