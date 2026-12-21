"""Tests for the branch-per-change workflow and the rescue path.

Real git repos (a bare "remote" plus a working clone standing in for the live
Node-RED project directory); Node-RED restarts are replaced by a recorder.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pairflow import change
from pairflow.config import ChangeConfig, load_clients

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _ident(repo: Path) -> None:
    _git(repo, "config", "user.email", "pairflow-tests@example.com")
    _git(repo, "config", "user.name", "Pairflow Tests")


@pytest.fixture
def env(tmp_path: Path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    live = tmp_path / "live"
    subprocess.run(["git", "clone", "-q", str(remote), str(live)], check=True)
    _ident(live)
    _git(live, "checkout", "-q", "-b", "main")
    (live / "flows.json").write_text('[{"id":"a"}]')
    _git(live, "add", "flows.json")
    _git(live, "commit", "-q", "-m", "init")
    _git(live, "push", "-q", "-u", "origin", "main")
    cred = tmp_path / "flows_cred.json"
    cred.write_text('{"$":"original"}')
    cfg = ChangeConfig(base_branch="main", state_dir=tmp_path / "state")
    restarts: list[int] = []

    def restart():
        restarts.append(1)
        return {"ready": True}

    return {
        "cfg": cfg, "live": live, "remote": remote, "cred": cred,
        "restart": restart, "restarts": restarts, "tmp": tmp_path,
    }


def _start(env, client="agent", name="My Fix"):
    return change.start(
        env["cfg"], env["live"], client, name, "fix things", credentials_file=env["cred"]
    )


# --- start ---------------------------------------------------------------- #


def test_start_creates_branch_and_lock(env):
    st = _start(env)
    assert st["branch"] == "change/my-fix"
    assert st["client"] == "agent"
    assert _git(env["live"], "rev-parse", "--abbrev-ref", "HEAD").strip() == "change/my-fix"
    assert change.read_state(env["cfg"])["status"] == "active"
    assert Path(st["credentials_snapshot"]).read_text() == '{"$":"original"}'


def test_start_refuses_second_change(env):
    _start(env)
    with pytest.raises(change.ChangeError, match="still active"):
        _start(env, client="other", name="x")


def test_start_refuses_dirty_tree(env):
    (env["live"] / "flows.json").write_text("[]")
    with pytest.raises(change.ChangeError, match="uncommitted"):
        _start(env)


def test_start_refuses_when_base_not_synced(env):
    (env["live"] / "flows.json").write_text("[1]")
    _git(env["live"], "commit", "-qam", "local only")
    with pytest.raises(change.ChangeError, match="differs from origin/main"):
        _start(env)


def test_start_needs_description(env):
    with pytest.raises(change.ChangeError, match="description"):
        change.start(env["cfg"], env["live"], "agent", "x", "  ")


def test_slugify():
    assert change.slugify("Küchen Licht: fix!") == "k-chen-licht-fix"
    with pytest.raises(change.ChangeError):
        change.slugify("!!!")


# --- write guard ----------------------------------------------------------- #


def test_guard_without_change(env):
    cfg, live = env["cfg"], env["live"]
    assert change.check_write(cfg, live, "local", require_change=False) is None
    with pytest.raises(change.ChangeError, match="No active change"):
        change.check_write(cfg, live, "agent", require_change=True)


def test_guard_holder_and_others(env):
    _start(env)
    cfg, live = env["cfg"], env["live"]
    assert change.check_write(cfg, live, "agent", require_change=True) is None
    with pytest.raises(change.ChangeError, match="held by 'agent'"):
        change.check_write(cfg, live, "other", require_change=True)
    warn = change.check_write(cfg, live, "local", require_change=False)
    assert "agent" in warn


def test_guard_wrong_branch_checked_out(env):
    _start(env)
    _git(env["live"], "checkout", "-q", "main")
    with pytest.raises(change.ChangeError, match="checked out"):
        change.check_write(env["cfg"], env["live"], "agent", require_change=True)


def test_guard_blocked(env):
    _start(env)
    change.rescue(env["cfg"], env["live"], env["cred"], env["restart"],
                  by="operator", reason="test")
    with pytest.raises(change.ChangeError, match="blocked"):
        change.check_write(env["cfg"], env["live"], "agent", require_change=True)
    assert "blocked" in change.check_write(env["cfg"], env["live"], "local", False)


def test_corrupt_state_counts_as_blocked(env):
    env["cfg"].effective_state_dir.mkdir(parents=True)
    (env["cfg"].effective_state_dir / "change.json").write_text("{nope")
    with pytest.raises(change.ChangeError, match="blocked"):
        change.check_write(env["cfg"], env["live"], "agent", require_change=True)


# --- rescue ---------------------------------------------------------------- #


def test_rescue_keeps_work_resets_and_blocks(env):
    _start(env)
    live = env["live"]
    (live / "flows.json").write_text('[{"id":"broken"}]')
    env["cred"].write_text('{"$":"changed"}')

    res = change.rescue(env["cfg"], live, env["cred"], env["restart"],
                        by="operator", reason="lights off")

    assert _git(live, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert (live / "flows.json").read_text() == '[{"id":"a"}]'
    assert env["cred"].read_text() == '{"$":"original"}'
    assert list(env["tmp"].glob("flows_cred.json.rescue-*.bak"))
    assert env["restarts"] == [1]
    assert res["branch_kept"] == "change/my-fix"
    # the broken state survives as a commit on the branch
    assert "broken" in _git(live, "show", "change/my-fix:flows.json")
    st = change.read_state(env["cfg"])
    assert st["status"] == "blocked" and st["reason"] == "lights off"
    assert st["client"] == "agent"


def test_rescue_on_dirty_base_stashes(env):
    live = env["live"]
    (live / "flows.json").write_text("[]")
    change.rescue(env["cfg"], live, env["cred"], env["restart"], by="op", reason="r")
    assert (live / "flows.json").read_text() == '[{"id":"a"}]'
    assert "pairflow rescue" in _git(live, "stash", "list")


def test_rescue_without_block_releases(env):
    _start(env)
    change.rescue(env["cfg"], env["live"], env["cred"], env["restart"],
                  by="agent", reason="abort", block=False)
    assert change.read_state(env["cfg"]) is None


def test_release(env):
    assert change.release(env["cfg"])["released"] is False
    _start(env)
    with pytest.raises(change.ChangeError, match="active"):
        change.release(env["cfg"])
    change.rescue(env["cfg"], env["live"], env["cred"], env["restart"], by="op", reason="r")
    assert change.release(env["cfg"])["released"] is True
    assert change.read_state(env["cfg"]) is None
    # free again: a new change can start
    _start(env, name="second try")


# --- submit / finish ------------------------------------------------------- #


def _commit_change(env, content='[{"id":"b"}]'):
    (env["live"] / "flows.json").write_text(content)
    _git(env["live"], "commit", "-qam", "change")


def test_submit_pushes_branch(env):
    _start(env)
    with pytest.raises(change.ChangeError, match="no commits"):
        change.submit(env["cfg"], env["live"], "agent", "t", "")
    _commit_change(env)
    res = change.submit(env["cfg"], env["live"], "agent", "t", "")
    assert res["pushed"] == "change/my-fix"
    assert _git(env["remote"], "branch", "--list", "change/my-fix").strip()
    with pytest.raises(change.ChangeError, match="belongs to"):
        change.submit(env["cfg"], env["live"], "other", "t", "")


def test_submit_refuses_uncommitted(env):
    _start(env)
    (env["live"] / "flows.json").write_text("[2]")
    with pytest.raises(change.ChangeError, match="Commit first"):
        change.submit(env["cfg"], env["live"], "agent", "t", "")


def _merge_on_remote(env, extra: bool = False):
    other = env["tmp"] / "reviewer"
    subprocess.run(["git", "clone", "-q", str(env["remote"]), str(other)], check=True)
    _ident(other)
    _git(other, "merge", "-q", "--no-ff", "-m", "merge", "origin/change/my-fix")
    if extra:
        (other / "flows.json").write_text('[{"id":"b"},{"id":"c"}]')
        _git(other, "commit", "-qam", "reviewer tweak")
    _git(other, "push", "-q", "origin", "main")


def test_finish_refuses_unmerged(env):
    _start(env)
    _commit_change(env)
    change.submit(env["cfg"], env["live"], "agent", "t", "")
    with pytest.raises(change.ChangeError, match="not merged"):
        change.finish(env["cfg"], env["live"], "agent",
                      env["live"] / "flows.json", env["restart"])


def test_finish_after_merge_same_flows_no_restart(env):
    _start(env)
    _commit_change(env)
    change.submit(env["cfg"], env["live"], "agent", "t", "")
    _merge_on_remote(env)
    res = change.finish(env["cfg"], env["live"], "agent",
                        env["live"] / "flows.json", env["restart"])
    assert res["now_on"] == "main"
    assert res["flows_changed_by_merge"] is False
    assert env["restarts"] == []
    assert change.read_state(env["cfg"]) is None
    assert not _git(env["live"], "branch", "--list", "change/my-fix").strip()


def test_finish_prunes_deleted_remote_branch(env):
    _start(env)
    _commit_change(env)
    change.submit(env["cfg"], env["live"], "agent", "t", "")
    _merge_on_remote(env)
    _git(env["remote"], "branch", "-D", "change/my-fix")  # "delete source branch"
    change.finish(env["cfg"], env["live"], "agent", env["live"] / "flows.json", env["restart"])
    assert not _git(env["live"], "branch", "-r", "--list", "origin/change/my-fix").strip()


def test_submit_glab_requests_source_branch_removal(env, monkeypatch):
    cfg = ChangeConfig(base_branch="main", state_dir=env["cfg"].state_dir, mr_tool="glab")
    env["cfg"] = cfg
    _start(env)
    _commit_change(env)
    seen = {}

    def fake_run_tool(project_dir, cmd):
        seen["cmd"] = cmd
        return "https://git.example/mr/1\n"

    monkeypatch.setattr(change, "_run_tool", fake_run_tool)
    res = change.submit(cfg, env["live"], "agent", "title", "")
    assert "--remove-source-branch" in seen["cmd"]
    assert res["mr_url"] == "https://git.example/mr/1"


def test_finish_restarts_when_merge_changed_flows(env):
    _start(env)
    _commit_change(env)
    change.submit(env["cfg"], env["live"], "agent", "t", "")
    _merge_on_remote(env, extra=True)
    res = change.finish(env["cfg"], env["live"], "agent",
                        env["live"] / "flows.json", env["restart"])
    assert res["flows_changed_by_merge"] is True
    assert env["restarts"] == [1]
    assert json.loads((env["live"] / "flows.json").read_text())[-1]["id"] == "c"


# --- clients file ---------------------------------------------------------- #


def test_load_clients(tmp_path: Path):
    p = tmp_path / "clients.toml"
    p.write_text('[clients.agent]\ntoken = "' + "x" * 32 + '"\n')
    assert load_clients(p) == {"x" * 32: "agent"}
    p.write_text('[clients.agent]\ntoken = "short"\n')
    with pytest.raises(ValueError, match="shorter"):
        load_clients(p)
    p.write_text('[clients.local]\ntoken = "' + "y" * 32 + '"\n')
    with pytest.raises(ValueError, match="reserved"):
        load_clients(p)
    p.write_text("")
    with pytest.raises(ValueError, match="No"):
        load_clients(p)
