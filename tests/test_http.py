"""End-to-end: `pairflow --http` with bearer tokens and the change guard."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

TOKEN = "t" * 40


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
    (proj / "flows.json").write_text('[{"id":"t1","type":"tab","label":"T"}]')
    for args in (
        ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
        ["add", "flows.json"], ["commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", "-C", str(proj), *args], check=True)
    (tmp_path / "clients.toml").write_text(f'[clients.agent]\ntoken = "{TOKEN}"\n')
    port = _free_port()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[node_red]\nflows_file = "{proj}/flows.json"\nproject_dir = "{proj}"\n'
        f'eager_reload = false\n'
        f'[change]\nbase_branch = "main"\nstate_dir = "{tmp_path}/state"\n'
        f'[http]\nport = {port}\nclients_file = "{tmp_path}/clients.toml"\n'
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "pairflow", "--config", str(cfg), "--http"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    for _ in range(100):
        try:
            httpx.get(url, timeout=0.5)
            break
        except httpx.RequestError:
            time.sleep(0.1)
    yield url
    proc.terminate()
    proc.wait(timeout=10)


def test_rejects_missing_token(server):
    r = httpx.post(server, json={}, headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_identity_and_guard(server):
    async with Client(server, auth=TOKEN) as c:
        st = (await c.call_tool("change_status")).data
        assert st["you"] == "agent"
        assert st["you_must_use_changes"] is True
        # reads are free
        tabs = (await c.call_tool("nr_list_tabs")).data
        assert tabs
        # writes need a change
        with pytest.raises(ToolError, match="No active change"):
            await c.call_tool(
                "nr_add_node", {"tab_id": "t1", "node_type": "comment"}
            )
        with pytest.raises(ToolError, match="No active change"):
            await c.call_tool("git_commit", {"message": "m"})
