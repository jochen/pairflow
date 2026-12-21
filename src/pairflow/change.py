"""Branch-per-change workflow and the operator's rescue path.

Node-RED runs straight from the project's working tree, so whatever branch is
checked out *is* the running system. This module keeps that safe when more
than one agent can edit flows:

* **One change at a time.** ``start`` creates ``<prefix><name>`` off the base
  branch and records a lock (who, which branch, base commit). Flow edits,
  credential edits, commits and deploys by a client that must follow the
  workflow are refused unless that client holds the lock and the lock's branch
  is checked out (``check_write``).
* **Merge is human.** ``submit`` pushes the branch and opens a merge/pull
  request; there is deliberately no merge operation. ``finish`` only accepts a
  change whose commits already reached ``<remote>/<base>``.
* **Rescue is always possible.** ``rescue`` (CLI: ``pairflow-rescue``) snapshots
  whatever is on the branch, checks out the base branch, restores the
  credential file to its pre-change state and restarts Node-RED. By default it
  leaves the lock *blocked* so no workflow client can continue until the
  operator runs ``pairflow-rescue --release``.

The lock lives in ``<state_dir>/change.json`` and is shared between every
pairflow process (stdio, HTTP, CLI) through an ``fcntl`` file lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import filecmp
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ChangeConfig

LOCAL_CLIENT = "local"

_NAME_RE = re.compile(r"[^a-z0-9]+")


class ChangeError(RuntimeError):
    """A workflow rule refused the operation."""


# --------------------------------------------------------------------------- #
# lock state                                                                  #
# --------------------------------------------------------------------------- #


def _state_file(cfg: ChangeConfig) -> Path:
    return cfg.effective_state_dir / "change.json"


@contextlib.contextmanager
def _locked(cfg: ChangeConfig) -> Iterator[None]:
    d = cfg.effective_state_dir
    d.mkdir(parents=True, exist_ok=True)
    with (d / "change.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_state(cfg: ChangeConfig) -> dict[str, Any] | None:
    p = _state_file(cfg)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # A corrupt lock must not silently free the system: treat as blocked.
        return {"status": "blocked", "reason": f"unreadable state file {p}"}


def _write_state(cfg: ChangeConfig, state: dict[str, Any] | None) -> None:
    p = _state_file(cfg)
    if state is None:
        p.unlink(missing_ok=True)
        return
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# git helpers                                                                 #
# --------------------------------------------------------------------------- #


def _git(project_dir: Path, *args: str, check: bool = True, timeout: float = 60.0) -> str:
    proc = subprocess.run(
        ["git", "-C", str(project_dir), *args],
        capture_output=True, text=True, timeout=timeout,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise ChangeError(f"git {' '.join(args)} failed (exit {proc.returncode}): {err}")
    return proc.stdout


def _branch(project_dir: Path) -> str:
    """Checked-out branch name, or "HEAD" when detached."""
    return _git(project_dir, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip() or "HEAD"


def _dirty_tracked(project_dir: Path) -> list[str]:
    out = _git(project_dir, "status", "--porcelain=v1", "--untracked-files=no")
    return [ln[3:] for ln in out.splitlines() if ln.strip()]


def _sha(project_dir: Path, rev: str = "HEAD") -> str:
    return _git(project_dir, "rev-parse", rev).strip()


def slugify(name: str) -> str:
    slug = _NAME_RE.sub("-", name.lower()).strip("-")[:48].strip("-")
    if not slug:
        raise ChangeError("change name must contain at least one letter or digit")
    return slug


# --------------------------------------------------------------------------- #
# write guard                                                                 #
# --------------------------------------------------------------------------- #


def check_write(
    cfg: ChangeConfig,
    project_dir: Path | None,
    client: str,
    require_change: bool,
) -> str | None:
    """Raise ChangeError if ``client`` may not mutate right now.

    Returns a warning string when the write is allowed but noteworthy (a
    non-workflow client writing while someone else holds a change).
    """
    state = read_state(cfg)
    if state is None:
        if require_change:
            raise ChangeError(
                "No active change. Call change_start(name, description) first; "
                "edits, commits and deploys happen on the change's own branch."
            )
        return None

    if state.get("status") == "blocked":
        if require_change:
            raise ChangeError(
                "Pairflow is blocked by the operator "
                f"({state.get('reason') or 'rescue'}, {state.get('blocked_at', '?')}). "
                "Node-RED was reset to the base branch. Ask the human to review "
                "and run `pairflow-rescue --release` before continuing."
            )
        return "pairflow is blocked for workflow clients after a rescue"

    holder = state.get("client")
    if holder != client:
        if require_change:
            raise ChangeError(
                f"Change {state.get('branch')!r} is held by {holder!r}. "
                "Only one change may be active at a time."
            )
        return f"writing into the active change {state.get('branch')!r} of {holder!r}"

    if project_dir is not None:
        current = _branch(project_dir)
        if current != state.get("branch"):
            raise ChangeError(
                f"Your change branch is {state.get('branch')!r} but {current!r} is "
                "checked out. Refusing to write; ask the human to check."
            )
    return None


# --------------------------------------------------------------------------- #
# operations                                                                  #
# --------------------------------------------------------------------------- #


def status(cfg: ChangeConfig, project_dir: Path) -> dict[str, Any]:
    state = read_state(cfg)
    return {
        "state": state or {"status": "free"},
        "checked_out": _branch(project_dir),
        "base_branch": cfg.base_branch,
        "dirty": _dirty_tracked(project_dir),
    }


def start(
    cfg: ChangeConfig,
    project_dir: Path,
    client: str,
    name: str,
    description: str,
    credentials_file: Path | None = None,
) -> dict[str, Any]:
    if not description or not description.strip():
        raise ChangeError("description must not be empty: say what the change is for")
    slug = slugify(name)
    branch = f"{cfg.branch_prefix}{slug}"

    with _locked(cfg):
        state = read_state(cfg)
        if state is not None:
            if state.get("status") == "blocked":
                raise ChangeError(
                    "Pairflow is blocked after a rescue; the human must run "
                    "`pairflow-rescue --release` first."
                )
            raise ChangeError(
                f"Change {state.get('branch')!r} by {state.get('client')!r} is still active."
            )

        current = _branch(project_dir)
        if current != cfg.base_branch:
            raise ChangeError(
                f"{current!r} is checked out, expected the base branch {cfg.base_branch!r}."
            )
        dirty = _dirty_tracked(project_dir)
        if dirty:
            raise ChangeError(f"Working tree has uncommitted changes: {dirty}")

        _git(project_dir, "fetch", "--quiet", cfg.remote, cfg.base_branch)
        remote_ref = f"{cfg.remote}/{cfg.base_branch}"
        local_sha, remote_sha = _sha(project_dir), _sha(project_dir, remote_ref)
        if local_sha != remote_sha:
            raise ChangeError(
                f"{cfg.base_branch} ({local_sha[:7]}) differs from {remote_ref} "
                f"({remote_sha[:7]}); the human has to sync it first."
            )
        exists = _git(project_dir, "branch", "--list", branch).strip()
        if exists:
            raise ChangeError(f"Branch {branch!r} already exists locally; pick another name.")

        _git(project_dir, "checkout", "-q", "-b", branch)

        snapshot = None
        if credentials_file is not None and credentials_file.is_file():
            snap = cfg.effective_state_dir / "credentials.snapshot"
            shutil.copy2(credentials_file, snap)
            snapshot = str(snap)

        new_state = {
            "status": "active",
            "client": client,
            "branch": branch,
            "base": cfg.base_branch,
            "base_sha": local_sha,
            "description": description.strip(),
            "started": _now(),
            "credentials_snapshot": snapshot,
            "mr_url": None,
        }
        _write_state(cfg, new_state)
    return new_state


def _require_holder(cfg: ChangeConfig, client: str) -> dict[str, Any]:
    state = read_state(cfg)
    if state is None:
        raise ChangeError("No active change.")
    if state.get("status") == "blocked":
        raise ChangeError("Pairflow is blocked after a rescue; ask the human.")
    if state.get("client") != client:
        raise ChangeError(f"Change {state.get('branch')!r} belongs to {state.get('client')!r}.")
    return state


def _run_tool(project_dir: Path, cmd: list[str]) -> str:
    proc = subprocess.run(cmd, cwd=project_dir, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise ChangeError(
            f"{cmd[0]} failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        )
    return proc.stdout + proc.stderr


def submit(
    cfg: ChangeConfig,
    project_dir: Path,
    client: str,
    title: str,
    description: str,
) -> dict[str, Any]:
    """Push the change branch and open (once) a merge/pull request."""
    with _locked(cfg):
        state = _require_holder(cfg, client)
        branch = state["branch"]
        if _branch(project_dir) != branch:
            raise ChangeError(f"{branch!r} is not checked out.")
        dirty = _dirty_tracked(project_dir)
        if dirty:
            raise ChangeError(f"Commit first, uncommitted: {dirty}")
        ahead = int(
            _git(project_dir, "rev-list", "--count", f"{state['base_sha']}..HEAD").strip()
        )
        if ahead == 0:
            raise ChangeError("The change branch has no commits yet.")

        _git(project_dir, "push", "--quiet", "-u", cfg.remote, branch, timeout=120)
        result: dict[str, Any] = {"pushed": branch, "commits": ahead}

        if state.get("mr_url"):
            result["mr_url"] = state["mr_url"]
            result["mr"] = "existing request updated by the push"
        elif cfg.mr_tool == "none":
            result["mr"] = "mr_tool is 'none'; open the request by hand"
        else:
            if not title or not title.strip():
                raise ChangeError("title must not be empty")
            body = (description or state["description"]).strip()
            body += f"\n\n---\nopened via pairflow change_submit by `{client}`"
            if cfg.mr_tool == "glab":
                cmd = [
                    "glab", "mr", "create", "--source-branch", branch,
                    "--target-branch", state["base"], "--title", title,
                    "--description", body, "--remove-source-branch", "--yes",
                ]
            else:
                cmd = [
                    "gh", "pr", "create", "--head", branch, "--base", state["base"],
                    "--title", title, "--body", body,
                ]
            out = _run_tool(project_dir, cmd)
            urls = re.findall(r"https?://\S+", out)
            state["mr_url"] = urls[-1] if urls else None
            _write_state(cfg, state)
            result["mr_url"] = state["mr_url"]
            result["mr"] = "opened"
    result["next"] = (
        "The human reviews and merges. After the merge call change_finish. "
        "Further commits on the branch can be pushed with change_submit again."
    )
    return result


def _is_merged(cfg: ChangeConfig, project_dir: Path, branch: str) -> bool:
    remote_ref = f"{cfg.remote}/{cfg.base_branch}"
    proc = subprocess.run(
        ["git", "-C", str(project_dir), "merge-base", "--is-ancestor", branch, remote_ref],
        capture_output=True, text=True,
    )
    if proc.returncode == 0:
        return True
    if cfg.mr_tool == "glab":  # squash merges are not ancestors; ask GitLab
        p = subprocess.run(
            ["glab", "mr", "view", branch, "--output", "json"],
            cwd=project_dir, capture_output=True, text=True, timeout=60,
        )
        if p.returncode == 0:
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(p.stdout).get("state") == "merged"
    if cfg.mr_tool == "gh":
        p = subprocess.run(
            ["gh", "pr", "view", branch, "--json", "state"],
            cwd=project_dir, capture_output=True, text=True, timeout=60,
        )
        if p.returncode == 0:
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(p.stdout).get("state") == "MERGED"
    return False


def finish(
    cfg: ChangeConfig,
    project_dir: Path,
    client: str,
    flows_file: Path,
    restart_fn,
) -> dict[str, Any]:
    """After the human merged: move the live tree to the updated base branch."""
    with _locked(cfg):
        state = _require_holder(cfg, client)
        branch = state["branch"]
        if _dirty_tracked(project_dir):
            raise ChangeError("Uncommitted changes on the branch; commit or abort.")
        # --prune: the merge usually deleted the source branch on the remote;
        # drop its stale remote-tracking ref too.
        _git(project_dir, "fetch", "--quiet", "--prune", cfg.remote)
        if not _is_merged(cfg, project_dir, branch):
            raise ChangeError(
                f"{branch!r} is not merged into {cfg.remote}/{cfg.base_branch} yet. "
                "Wait for the human to merge."
            )
        before = flows_file.read_bytes()
        _git(project_dir, "checkout", "-q", cfg.base_branch)
        _git(project_dir, "merge", "--quiet", "--ff-only", f"{cfg.remote}/{cfg.base_branch}")
        after = flows_file.read_bytes()
        result: dict[str, Any] = {
            "branch": branch,
            "now_on": cfg.base_branch,
            "head": _sha(project_dir)[:7],
        }
        _git(project_dir, "branch", "-D", branch, check=False)
        if before != after:
            result["flows_changed_by_merge"] = True
            result["deploy"] = restart_fn()
        else:
            result["flows_changed_by_merge"] = False
        _write_state(cfg, None)
    return result


def rescue(
    cfg: ChangeConfig,
    project_dir: Path,
    credentials_file: Path | None,
    restart_fn,
    *,
    by: str,
    reason: str,
    block: bool = True,
    restart: bool = True,
) -> dict[str, Any]:
    """Put the live tree back on the base branch and restart Node-RED.

    Never discards work: uncommitted changes on a change branch become a
    snapshot commit on that branch, uncommitted changes on the base branch go
    to ``git stash``. Steps that fail are reported; the function keeps going
    where that is still safe.
    """
    steps: list[str] = []
    with _locked(cfg):
        state = read_state(cfg) or {}
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")

        # 1. block first, so no workflow client writes in between.
        if block:
            _write_state(cfg, {
                **state,
                "status": "blocked",
                "blocked_at": _now(),
                "blocked_by": by,
                "reason": reason,
                "previous_status": state.get("status", "free"),
            })
            steps.append("lock set to blocked")

        # 2. abort half-finished git operations.
        gitdir = Path(_git(project_dir, "rev-parse", "--absolute-git-dir").strip())
        for marker, cmd in (
            ("MERGE_HEAD", ["merge", "--abort"]),
            ("rebase-merge", ["rebase", "--abort"]),
            ("rebase-apply", ["rebase", "--abort"]),
            ("CHERRY_PICK_HEAD", ["cherry-pick", "--abort"]),
        ):
            if (gitdir / marker).exists():
                _git(project_dir, *cmd, check=False)
                steps.append(f"git {' '.join(cmd)}")

        # 3. keep whatever is not committed.
        current = _branch(project_dir)
        if _dirty_tracked(project_dir) or _git(
            project_dir, "ls-files", "--others", "--exclude-standard"
        ).strip():
            if current not in (cfg.base_branch, "HEAD"):
                _git(project_dir, "add", "-A")
                _git(project_dir, "commit", "-q", "--no-verify", "-m",
                     f"pairflow rescue snapshot {ts} ({reason})")
                steps.append(f"uncommitted work saved as commit on {current}")
            else:
                _git(project_dir, "stash", "push", "-u", "-m", f"pairflow rescue {ts}")
                steps.append("uncommitted work on the base branch saved with git stash")

        # 4. back to base.
        if current != cfg.base_branch:
            _git(project_dir, "checkout", "-q", "-f", cfg.base_branch)
            steps.append(f"checked out {cfg.base_branch} (was {current})")
        else:
            steps.append(f"already on {cfg.base_branch}")

        # 5. credentials back to the pre-change snapshot.
        snap = state.get("credentials_snapshot")
        if credentials_file is not None and snap and Path(snap).is_file():
            if not credentials_file.is_file() or not filecmp.cmp(
                snap, credentials_file, shallow=False
            ):
                if credentials_file.is_file():
                    shutil.copy2(credentials_file, f"{credentials_file}.rescue-{ts}.bak")
                shutil.copy2(snap, credentials_file)
                steps.append("credential file restored from the change-start snapshot")
            else:
                steps.append("credential file unchanged")

        if not block:
            _write_state(cfg, None)
            steps.append("lock released")

    result: dict[str, Any] = {
        "steps": steps,
        "branch_kept": current if current != cfg.base_branch else None,
        "head": _sha(project_dir)[:7],
    }
    # 6. restart outside the file lock (it can take a while).
    if restart:
        result["restart"] = restart_fn()
    return result


def release(cfg: ChangeConfig) -> dict[str, Any]:
    """Operator: lift the block after a rescue."""
    with _locked(cfg):
        state = read_state(cfg)
        if state is None:
            return {"released": False, "note": "nothing to release"}
        if state.get("status") != "blocked":
            raise ChangeError(
                f"Change {state.get('branch')!r} by {state.get('client')!r} is active, "
                "not blocked; use `pairflow-rescue` to stop it."
            )
        _write_state(cfg, None)
    return {"released": True, "was": state}
