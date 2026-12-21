"""Git workflow operations inside the Node-RED project directory.

Pairflow patches the flows file directly on disk. To stay coherent with the
host's git-based review and rollback workflow, these helpers expose the
common git operations the AI needs as structured calls: `status` to see
what's pending, `diff` to show the change, `log` to recall recent history,
and `commit` to land changes when the human OKs it.

All operations run as ``git -C <project_dir>``; no chdir, no environment
manipulation. The configured ``project_dir`` is validated to be an actual
git repo before any call goes out.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


def _require_repo(project_dir: Path) -> None:
    if not project_dir or not project_dir.exists():
        raise ValueError(f"project_dir does not exist: {project_dir}")
    if not (project_dir / ".git").exists():
        raise ValueError(f"Not a git repository: {project_dir}")


def _short(arg: str) -> str:
    """Keep error messages readable: long/multi-line args (commit messages)."""
    if "\n" in arg or len(arg) > 60:
        return "<…>"
    return arg


def _git(project_dir: Path, *args: str, timeout: float = 30.0) -> str:
    _require_repo(project_dir)
    cmd = ["git", "-C", str(project_dir), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        shown = " ".join(_short(a) for a in args)
        raise RuntimeError(f"git {shown} failed (exit {proc.returncode}): {err}")
    return proc.stdout


# --- status --------------------------------------------------------------- #


def status(project_dir: Path) -> dict[str, Any]:
    """Return parsed status for the working tree.

    Result shape::

        {
            "branch": "main",
            "ahead": 0,
            "behind": 0,
            "clean": True,
            "files": [{"status": "M ", "path": "foo.txt"}, ...]
        }
    """
    raw = _git(project_dir, "status", "--porcelain=v1", "-b")
    lines = raw.splitlines()
    branch = ""
    ahead = 0
    behind = 0
    files: list[dict[str, Any]] = []

    for ln in lines:
        if ln.startswith("##"):
            # e.g. '## main...origin/main [ahead 1, behind 2]'
            body = ln[3:]
            head = body.split(" ", 1)[0]
            branch = head.split("...", 1)[0]
            if "[" in body:
                bracket = body[body.index("[") + 1 : body.rindex("]")]
                for part in bracket.split(","):
                    part = part.strip()
                    if part.startswith("ahead "):
                        ahead = int(part.removeprefix("ahead "))
                    elif part.startswith("behind "):
                        behind = int(part.removeprefix("behind "))
        elif len(ln) >= 3:
            files.append({"status": ln[:2], "path": ln[3:]})

    return {
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "clean": not files,
        "files": files,
    }


# --- diff ----------------------------------------------------------------- #


def diff(
    project_dir: Path,
    path: str | None = None,
    staged: bool = False,
    stat: bool = True,
    max_bytes: int = 16_000,
) -> dict[str, Any]:
    """Return the diff of the working tree (or the index, if ``staged``).

    With ``stat=True`` (default) only the numstat summary is returned
    (per-file added/removed line counts) — this keeps the response small
    even when the underlying diff is a multi-megabyte flows.json change.
    Pass ``stat=False`` for the full unified diff.

    ``path`` (optional) restricts both views to a single file.

    For full diffs, the body is capped at ``max_bytes`` characters
    (0 disables) and ``diff_truncated`` / ``diff_full_bytes`` are reported
    when truncation occurs.
    """
    base = ["diff", "--no-color"]
    if staged:
        base.append("--cached")
    pathspec: list[str] = ["--", path] if path else []

    if stat:
        raw = _git(project_dir, *base, "--numstat", *pathspec)
        files: list[dict[str, Any]] = []
        for ln in raw.splitlines():
            parts = ln.split("\t", 2)
            if len(parts) != 3:
                continue
            added, removed, fpath = parts
            files.append({
                "added": None if added == "-" else int(added),
                "removed": None if removed == "-" else int(removed),
                "path": fpath,
            })
        return {"staged": staged, "path": path, "stat": True, "files": files}

    raw = _git(project_dir, *base, *pathspec)
    result: dict[str, Any] = {
        "staged": staged,
        "path": path,
        "stat": False,
        "diff": raw,
        "bytes": len(raw),
    }
    if max_bytes and len(raw) > max_bytes:
        result["diff"] = raw[:max_bytes]
        result["diff_truncated"] = True
        result["diff_full_bytes"] = len(raw)
    return result


# --- commit --------------------------------------------------------------- #


def commit(
    project_dir: Path,
    message: str,
    paths: list[str] | None = None,
    allow_empty: bool = False,
    stage_tracked_if_empty: bool = False,
    trailer: str | None = None,
) -> dict[str, Any]:
    """Stage the given ``paths`` (if any) and commit with ``message``.

    If ``paths`` is None or empty, whatever is already staged is committed —
    matching plain ``git commit -m``. With ``stage_tracked_if_empty`` and an
    empty index, all modified tracked files are staged first (``git add -u``).
    ``trailer`` (e.g. ``"Change-Client: x"``) is appended as a git trailer.
    ``allow_empty`` is off by default so a no-op commit raises rather than
    silently succeeding.
    """
    if not message or not message.strip():
        raise ValueError("commit message must not be empty")

    if paths:
        _git(project_dir, "add", "--", *paths)
    elif stage_tracked_if_empty and not _git(
        project_dir, "diff", "--cached", "--name-only"
    ).strip():
        _git(project_dir, "add", "-u")

    if trailer:
        message = message.rstrip() + "\n\n" + trailer

    if not allow_empty and not _git(project_dir, "diff", "--cached", "--name-only").strip():
        raise RuntimeError(
            "nothing to commit: no staged changes and no modified tracked files"
            if stage_tracked_if_empty or paths
            else "nothing to commit: nothing is staged (pass paths, or stage first)"
        )

    args = ["commit", "-m", message]
    if allow_empty:
        args.append("--allow-empty")
    raw = _git(project_dir, *args)

    sha = _git(project_dir, "rev-parse", "HEAD").strip()
    return {"sha": sha, "short_sha": sha[:7], "message": message, "output": raw.strip()}


# --- log ------------------------------------------------------------------ #


def log(project_dir: Path, count: int = 10) -> list[dict[str, str]]:
    """Return the last ``count`` commits as structured records.

    Each record: ``{"sha", "short_sha", "date", "author", "subject"}``.
    Dates are ISO 8601 with timezone offset (``--date=iso-strict``).
    """
    if count < 1:
        raise ValueError("count must be >= 1")
    fmt = "%H%x00%h%x00%aI%x00%an%x00%s"
    raw = _git(
        project_dir,
        "log",
        f"-n{count}",
        f"--pretty=format:{fmt}",
        "--date=iso-strict",
    )
    commits: list[dict[str, str]] = []
    for ln in raw.splitlines():
        parts = ln.split("\x00")
        if len(parts) == 5:
            commits.append({
                "sha": parts[0],
                "short_sha": parts[1],
                "date": parts[2],
                "author": parts[3],
                "subject": parts[4],
            })
    return commits
