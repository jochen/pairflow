"""Pairflow MCP server.

Tier 1 (flow surgery — synchronous; touches the flows file on disk):
  Reads:  nr_list_tabs, nr_list_nodes, nr_get_node
  Writes: nr_add_node, nr_update_node, nr_delete_node, nr_wire, nr_unwire,
          nr_validate_function
  Run:    nr_run_function (sandboxed; node subprocess, no deploy)
  Creds:  nr_set_credentials, nr_list_credentials, nr_delete_credentials

Tier 2 (verification — most are async; talks to NR, MQTT, systemd):
  Deploy:   nr_deploy
  Trigger:  nr_inject
  Inspect:  nr_tail_debug, nr_journal
  Trace:    nr_trace_pipeline (inject + debug + mqtt in one atomic call)
  MQTT:     mqtt_sub_collect, mqtt_pub, mqtt_pub_and_observe

Tier 3 (git workflow inside the Node-RED project directory):
  git_status, git_diff, git_log, git_commit

Tier 4 (Home Assistant MQTT Discovery helpers):
  ha_discovery_list, ha_discovery_validate

Change workflow (see pairflow.change):
  change_status, change_start, change_submit, change_finish, change_abort
  Mutating tools (flow edits, credential edits, nr_deploy, git_commit) are
  guarded: workflow clients may only use them inside their own active change.
"""

from __future__ import annotations

import functools
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token

from . import (
    change,
    flows,
    function_runner,
    git_ops,
    ha_discovery,
    mqtt,
    nr_admin,
    service,
    tracing,
    validate,
    writer,
)
from . import (
    credentials as _credentials,
)
from .config import Config
from .usage_log import UsageLogger

_INSTRUCTIONS = """\
Pairflow edits a live Node-RED instance: the checked-out branch of the project
directory is the running system.

Workflow (enforced for remote clients; check change_status first):
1. change_start(name, description) once per change — one feature or fix, not
   one edit. It creates a branch off the base branch and takes the lock.
2. Edit with nr_* tools, nr_deploy to make it live, verify (nr_tail_debug,
   nr_journal, mqtt_*), git_commit in sensible steps.
3. change_submit(title, description) pushes and opens the merge request.
   You cannot merge; the human does. Then call change_finish.
4. If it cannot be completed, or broke something you can't fix quickly:
   change_abort(reason). The work stays on the branch.

If change_status says "blocked", the human reset Node-RED to the base branch
(pairflow-rescue). Stop changing things and wait for them.

Working style:
- Edits touching more than one or two nodes: one nr_apply call (atomic,
  "$ref" ids for new nodes) instead of many single calls.
- git_commit without paths commits the modified tracked files.
- Keep tool output small (max_matches / max_snippet_chars on nr_search_flows,
  code="signatures" or "omit" on nr_get_node) and turns short.
- Waiting tools (mqtt_sub_collect, mqtt_pub_and_observe, nr_tail_debug,
  nr_trace_pipeline) block for `seconds`: keep that ≤ 30 s and never poll in a
  loop for slow events like device pairing — ask the human or wait outside
  the turn.
- If pairflow tools seem to be missing or fail: stop and report. Never work
  around pairflow by editing files, restarting Node-RED, committing or
  deploying through other channels (shell, ssh, the Node-RED admin API).
- A Node-RED restart (nr_deploy) never disconnects you: pairflow is a
  separate process and keeps running. Tools that vanish mid-turn are a
  client-side problem: end the turn and continue in the next one. Do not fall
  back to raw HTTP/JSON-RPC calls.
"""


def build_server(config: Config, auth: Any = None) -> FastMCP:
    mcp = FastMCP(name="pairflow", instructions=_INSTRUCTIONS, auth=auth)
    flows_file = config.node_red.flows_file

    # Per-call usage logger; no-op when telemetry.usage_log is false.
    # `tool` wraps every MCP tool with the logger so new tools auto-inherit
    # the instrumentation — see CONTRIBUTING.md and src/pairflow/usage_log.py.
    usage = UsageLogger.from_config(config.telemetry)

    def tool(fn):
        return mcp.tool(usage.wrap(fn))

    # ---- change workflow guard ------------------------------------------ #

    def _client() -> str:
        """Identity of the caller: the HTTP token's client, or 'local' (stdio)."""
        try:
            tok = get_access_token()
        except Exception:  # noqa: BLE001 — no request context (stdio, tests)
            tok = None
        return tok.client_id if tok is not None else change.LOCAL_CLIENT

    def _require_change(client: str) -> bool:
        return client != change.LOCAL_CLIENT or config.change.local_require_change

    def write_tool(fn):
        """Register a mutating tool behind the change-workflow guard."""

        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            client = _client()
            warning = change.check_write(
                config.change,
                config.node_red.project_dir,
                client,
                _require_change(client),
            )
            result = fn(*args, **kwargs)
            if warning and isinstance(result, dict):
                result.setdefault("change_warning", warning)
            return result

        return tool(guarded)

    # ---- early editor-warning arming ------------------------------------ #

    # Pairflow patches flows.json on disk; the running NR instance is blind to
    # that until nr_deploy restarts it. In that gap a human deploy from an open
    # editor would overwrite our disk edits. To close it, the first mutating
    # write since the last deploy fires one Admin-API `reload`: NR re-reads the
    # file, its revision advances past the editor's, and both the "flows
    # changed" warning and the 409 version-mismatch guard arm immediately —
    # long before this session could end. One reload per batch is enough;
    # further edits keep disk ahead of the (now stale) editor revision.
    # `_armed` is reset by nr_deploy. Best-effort: a reload failure never fails
    # the write that already succeeded on disk.
    armed = {"value": False}

    def _mtime() -> float | None:
        try:
            return writer.current_mtime(flows_file)
        except OSError:
            return None

    def _arm(result: Any, before_mtime: float | None) -> Any:
        if not config.node_red.eager_reload or armed["value"]:
            return result
        after = _mtime()
        # Nothing was written (e.g. an idempotent no-op): leave disarmed so the
        # next real change still triggers the reload.
        if after is None or (before_mtime is not None and abs(after - before_mtime) <= 1e-6):
            return result
        try:
            rev = nr_admin.reload(config.node_red.admin_url)
            armed["value"] = True
            if isinstance(result, dict):
                result.setdefault("editor_warning_armed", True)
                result.setdefault("reload_rev", rev.get("rev"))
        except Exception as exc:  # noqa: BLE001 — arming is best-effort
            if isinstance(result, dict):
                result["editor_warning_armed"] = False
                result["editor_warning_error"] = str(exc)
        return result

    # ============================================================ #
    # Tier 1 — flow surgery                                          #
    # ============================================================ #

    # ---- read ----------------------------------------------------------- #

    @tool
    def nr_list_tabs(include_info: bool = False) -> list[dict[str, Any]]:
        """List all tabs (workspaces) in the Node-RED flows file.

        `include_info=True` adds each tab's markdown info notes; off by
        default because those notes can be long.
        """
        return flows.list_tabs(flows_file, include_info=include_info)

    @tool
    def nr_list_nodes(
        tab_id: str | None = None,
        node_type: str | None = None,
        name_contains: str | None = None,
        summary: bool | None = None,
    ) -> dict[str, Any]:
        """List nodes; returns either a summary or a filtered list.

        With no filter set, the default is a summary (counts per tab and
        per node type) — calling it unfiltered on a 2000+ node flow would
        otherwise dump a huge response. Pass any of `tab_id`, `node_type`,
        `name_contains` to get the per-node list (compact: id, type, name,
        tab, x, y, disabled). Use `nr_get_node` for the full config of a
        single node.

        `summary=False` forces the full list even without filters;
        `summary=True` forces a summary even with filters.
        """
        return flows.list_nodes(
            flows_file,
            tab_id=tab_id,
            node_type=node_type,
            name_contains=name_contains,
            summary=summary,
        )

    @tool
    def nr_get_node(
        node_id: str,
        code: str = "signatures",
        include_sources: bool = False,
    ) -> dict[str, Any] | None:
        """Return a node by id, or null if not found.

        For function nodes, `code` controls how the JS body is rendered:
          * `"signatures"` (default) — replaces `func` with `func_summary`
            (line/char count, first lines, declared helpers, node.on events).
          * `"full"` — full body, useful when you need to edit it.
          * `"omit"` — drop the body entirely.

        `include_sources=True` adds a `sources` list to the result — one
        entry per upstream connection into this node (the reverse of `wires`).
        Each entry: `{source_id, source_type, source_name, source_tab,
        port_index}`. Default off; only pay for the full-flow walk when needed.
        """
        return flows.get_node(flows_file, node_id, code=code, include_sources=include_sources)

    @tool
    def nr_list_dangling(
        tab_id: str | None = None,
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        """Find dangling link nodes — link-ins with no source or dead peers,
        link-outs with empty or all-missing peer lists.

        Useful during refactor work to answer "are there orphan link-ins (no
        source) or orphan link-outs (no target) on this tab?" without running
        the full doctor pipeline.

        `tab_id`: restrict the scan to one tab; default scans all tabs.

        `types`: which node kinds to check; default is both
        ``["link in", "link out"]``. Pass a single-element list to limit to
        one kind.

        **Dangling rules:**

        * ``link out`` — dangling if ``.links`` is absent (``no_links_field``),
          empty (``link_out_empty_links``), or every listed peer id is missing
          from the flow (``all_peers_missing``).
        * ``link in`` — dangling if every id in its own ``.links`` is missing
          (``all_peers_missing``), *or* if no ``link out`` anywhere references
          this node's id (``link_in_no_source``).  The first failing rule wins.

        Response shape::

            {
                "tab_id": str | null,
                "total_checked": int,
                "dangling_count": int,
                "dangling": [
                    {
                        "node_id": str,
                        "type": "link in" | "link out",
                        "name": str,
                        "tab": str | null,
                        "reason": "no_links_field" | "link_out_empty_links"
                                  | "all_peers_missing" | "link_in_no_source",
                        "broken_peers": [str, ...],
                    },
                    ...
                ],
            }

        Response size is bounded: only link-node entries are included (typically
        a small fraction of the total flow), and ``broken_peers`` lists only the
        missing ids, not full node objects.
        """
        return flows.list_dangling(flows_file, tab_id=tab_id, types=types)

    @tool
    def nr_search_flows(
        query: str,
        fields: list[str] | None = None,
        regex: bool = False,
        case_sensitive: bool = False,
        max_matches: int = 100,
        max_snippet_chars: int = 120,
    ) -> dict[str, Any]:
        """Search all string values in the flows.json document.

        Walks every node recursively and matches `query` against every string
        field — function bodies (`func`), MQTT topics, switch/change rules,
        template payloads, node-id references in `links` arrays, etc.

        By default: substring match, case-insensitive, first 100 matches, up
        to 120 characters of snippet context per match.

        **Parameters**

        * `query` — the search term (must be non-empty).
        * `fields` — restrict to specific field names only, matched at any
          depth.  E.g. ``["func"]`` searches only function-node bodies;
          ``["topic"]`` searches only topic fields; ``["links"]`` searches ids
          inside link arrays.  ``null`` (default) searches all string fields.
        * `regex` — treat `query` as a Python ``re.search`` pattern.  An
          invalid pattern raises an error immediately.
        * `case_sensitive` — default ``false`` (case-insensitive).
        * `max_matches` — cap on returned match objects (default 100); when
          the real count exceeds this, `truncated` is set and `total_matches`
          reports the full count so you can narrow the query or raise the cap.
        * `max_snippet_chars` — cap on the `snippet` string per match (default
          120).  When the matched value is longer, `snippet_truncated: true` and
          `snippet_full_chars` are set.  Pass ``0`` to disable truncation.

        **Return shape**

        ```json
        {
          "query": "...",
          "regex": false,
          "total_matches": 7,
          "returned": 7,
          "truncated": false,
          "matches": [
            {
              "node_id": "a1b2c3d4e5f6a1b2",
              "type": "function",
              "name": "Format sensor",
              "tab": "tab-id-here",
              "field_path": "func",
              "snippet": "...matched text...",
              "snippet_truncated": false
            },
            ...
          ]
        }
        ```

        **Examples**

        Search for a specific MQTT topic fragment across all node types:
        ``nr_search_flows(query="sensors/climate")``

        Find all function nodes that reference `msg.topic`:
        ``nr_search_flows(query="msg.topic", fields=["func"])``

        Locate a node by its id appearing in a `links` array:
        ``nr_search_flows(query="a1b2c3d4e5f6a1b2", fields=["links"])``

        Use a regex to find any `payload` that looks like a float:
        ``nr_search_flows(query=r"\\d+\\.\\d+", regex=True, fields=["payload"])``
        """
        return flows.search_flows(
            flows_file,
            query=query,
            fields=fields,
            regex=regex,
            case_sensitive=case_sensitive,
            max_matches=max_matches,
            max_snippet_chars=max_snippet_chars,
        )

    # ---- credentials ---------------------------------------------------- #

    # Credential writes bypass the eager-reload helper intentionally:
    # they touch the *credential store* file, not flows.json, so NR's revision
    # counter is not involved.  A deploy (full restart) is always required for
    # the runtime to pick up the new credential.

    @write_tool
    def nr_set_credentials(
        node_id: str,
        credentials: dict[str, Any],
        merge: bool = True,
    ) -> dict[str, Any]:
        """Write or merge credentials for a node into the encrypted credential store.

        This is the ONLY reliable way to set Node-RED credentials from outside
        the editor.  Two approaches that do NOT work have been tested and ruled
        out: (a) embedding credentials inline in flows.json (Node-RED ignores
        them on startup), and (b) using the POST /flows Admin-API deploy with
        inline credentials (the POST returns 200 but the credential never
        reaches the runtime store).

        What this tool does instead:

          1. Reads the credential secret transiently from settings.js
             (or .config.runtime.json as a fallback).  The secret is held
             in a local variable only — never stored in pairflow config,
             never logged, never returned.
          2. Reads and decrypts the existing credential store file
             (``<flows_stem>_cred.json`` or the explicit ``credentials_file``
             from pairflow config).
          3. Merges (or replaces) the credentials for ``node_id`` in the
             store.
          4. Re-encrypts and atomically writes the store back to disk,
             using optimistic locking (same mtime-check pattern as
             ``nr_update_node``).

        **A deploy is required** — use ``nr_deploy`` after this call.
        Credentials are NOT picked up by the eager reload that other write
        tools trigger; only a full Node-RED restart reads the cred store.

        Parameters
        ----------
        node_id:
            The Node-RED node id that owns these credentials.
        credentials:
            Dict of credential fields, e.g. ``{"username": "admin",
            "password": "s3cr3t"}``.  Values are encrypted on disk and never
            appear in tool responses or logs.
        merge:
            When ``True`` (default), existing fields for the node are kept and
            ``credentials`` is merged on top.  Set ``False`` to replace the
            entire credential entry for the node.

        Returns
        -------
        ``{node_id, keys_set, merged, deploy_required, hint}`` —
        field *names* only; values are never returned.
        """
        user_dir = config.node_red.effective_user_dir
        cred_file = config.node_red.effective_credentials_file
        secret = _credentials.resolve_secret(user_dir)
        result = _credentials.set_node_credentials(
            cred_file, node_id, credentials, secret, merge=merge,
        )
        result["deploy_required"] = True
        result["hint"] = (
            "Credential written to the store. Run nr_deploy (Node-RED restart) "
            "for it to take effect; credentials are NOT picked up by the eager reload."
        )
        return result

    @tool
    def nr_list_credentials() -> dict[str, Any]:
        """List all nodes that have stored credentials, with field names only.

        Reads and decrypts the credential store, then returns one entry per
        node with the sorted list of field names (e.g. ``["password",
        "username"]``).  Credential *values* are never included — this tool
        is safe to call in any context without leaking secrets.

        Returns
        -------
        ``{"count": int, "nodes": [{"node_id": str, "keys": [str, ...]}, …]}``

        When the credential file does not yet exist, ``count`` is 0 and
        ``nodes`` is empty.
        """
        user_dir = config.node_red.effective_user_dir
        cred_file = config.node_red.effective_credentials_file
        secret = _credentials.resolve_secret(user_dir)
        return _credentials.list_node_credentials(cred_file, secret)

    @write_tool
    def nr_delete_credentials(
        node_id: str,
        missing_ok: bool = False,
    ) -> dict[str, Any]:
        """Remove credentials for ``node_id`` from the encrypted credential store.

        Like ``nr_set_credentials``, this writes the credential store file
        directly (not via flows.json).  A deploy is required for the change
        to take effect in the running Node-RED instance.

        Parameters
        ----------
        node_id:
            The Node-RED node id whose credentials to remove.
        missing_ok:
            When ``True``, a non-existent node id returns
            ``{deleted: null, found: false}`` instead of raising — useful
            for cleanup loops over stale id lists.

        Returns
        -------
        ``{deleted, found, deploy_required, hint}``
        """
        user_dir = config.node_red.effective_user_dir
        cred_file = config.node_red.effective_credentials_file
        secret = _credentials.resolve_secret(user_dir)
        result = _credentials.delete_node_credentials(
            cred_file, node_id, secret, missing_ok=missing_ok,
        )
        result["deploy_required"] = True
        result["hint"] = (
            "Credential removed from the store. Run nr_deploy (Node-RED restart) "
            "for it to take effect; credentials are NOT picked up by the eager reload."
        )
        return result

    # ---- write ---------------------------------------------------------- #

    @write_tool
    def nr_add_node(
        tab_id: str,
        node_type: str,
        props: dict[str, Any] | None = None,
        x: int | None = None,
        y: int | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any]:
        """Add a new node to a tab. For function nodes, validates JS first.

        Adding several nodes or wiring them up? Use nr_apply (one call, atomic).
        """
        before = _mtime()
        return _arm(
            flows.add_node(
                flows_file,
                tab_id=tab_id,
                node_type=node_type,
                props=props,
                x=x,
                y=y,
                node_id=node_id,
            ),
            before,
        )

    @write_tool
    def nr_update_node(
        node_id: str,
        patch: dict[str, Any],
        verbose: bool = True,
    ) -> dict[str, Any]:
        """Apply a shallow patch to a node. id/type/z are not patchable.

        ``verbose=True`` (default) returns the full post-patch node body.
        ``verbose=False`` returns only ``{ok, node_id, applied_keys}`` — useful
        in auto-refactor loops where the full body is not needed and token cost
        matters.

        When ``active`` is patched on a ``debug``-type node, the verbose
        response includes a ``hint`` key reminding you to call ``nr_deploy``
        for the change to take effect.
        """
        before = _mtime()
        return _arm(flows.update_node(flows_file, node_id, patch, verbose=verbose), before)

    @write_tool
    def nr_delete_node(node_id: str, missing_ok: bool = False) -> dict[str, Any]:
        """Delete a node and clean up wire/link references in other nodes.

        With `missing_ok=True`, a non-existent id returns
        `{deleted: null, references_removed: 0, found: false}` instead of
        raising — useful for cleanup loops over stale id lists.
        """
        before = _mtime()
        return _arm(flows.delete_node(flows_file, node_id, missing_ok=missing_ok), before)

    @write_tool
    def nr_wire(src_id: str, src_port: int, dst_id: str) -> dict[str, Any]:
        """Connect `src_id` to `dst_id`. Idempotent.

        For `link out` → `link in` pairs, the `.links` array on *both* nodes
        is updated (NR's editor expects this; setting only the link-out side
        works at runtime but the editor shows "no input connected" at the
        link-in). `src_port` is ignored in that case.

        For all other node types, this writes the regular `src.wires[src_port]`
        connection. Mixing link and non-link nodes raises `ValueError`.

        Returns `{src, dst, added, kind}` where `kind` is `"link"` or `"wire"`.
        """
        before = _mtime()
        return _arm(flows.wire(flows_file, src_id=src_id, src_port=src_port, dst_id=dst_id), before)

    @write_tool
    def nr_unwire(src_id: str, src_port: int, dst_id: str) -> dict[str, Any]:
        """Disconnect `src_id` from `dst_id`. Symmetric to `nr_wire`.

        Link pairs are removed from both nodes' `.links`; wire pairs from
        `src.wires[src_port]`. `src_port` is ignored for link pairs.
        """
        before = _mtime()
        return _arm(flows.unwire(flows_file, src_id=src_id, src_port=src_port, dst_id=dst_id), before)

    @write_tool
    def nr_apply(ops: list[dict[str, Any]]) -> dict[str, Any]:
        """Several flow edits in ONE call and ONE atomic write — all or nothing.

        Prefer this over many single nr_add_node / nr_update_node / nr_wire
        calls whenever a change touches more than one or two nodes: it is
        faster, keeps your turn short, and a failing op leaves the flows file
        untouched (the error names the op index).

        Each op is a dict with "op" plus the same arguments as the single tool:
          {"op": "add", "tab_id", "node_type", "props"?, "x"?, "y"?, "node_id"?, "ref"?}
          {"op": "update", "node_id", "patch"}
          {"op": "delete", "node_id", "missing_ok"?}
          {"op": "wire", "src_id", "src_port"? (default 0), "dst_id"}
          {"op": "unwire", "src_id", "src_port"? (default 0), "dst_id"}

        An "add" with "ref": "name" binds the new node's id; later ops use
        "$name" wherever an id is expected — also inside props/patch values
        such as "wires": [["$name"]] or "links": ["$name"]. Function bodies
        are syntax-checked like in the single tools.

        Example:
          [{"op":"add","ref":"fn","tab_id":"t1","node_type":"function",
            "props":{"name":"map","func":"return msg;"},"x":300,"y":100},
           {"op":"add","ref":"out","tab_id":"t1","node_type":"mqtt out",
            "props":{"topic":"x/set","broker":"b1"},"x":500,"y":100},
           {"op":"wire","src_id":"$fn","dst_id":"$out"},
           {"op":"wire","src_id":"existing-node","src_port":2,"dst_id":"$fn"}]

        Returns {applied, refs: {name: id}, results: [...]} (compact per op).
        """
        before = _mtime()
        return _arm(flows.apply_ops(flows_file, ops), before)

    @tool
    def nr_validate_function(code: str) -> dict[str, Any]:
        """Syntax-check a function-node body without writing it."""
        result = validate.validate_function(code)
        return {"ok": result.ok, "error": result.error}

    @tool
    async def nr_run_function(
        node_id: str,
        msg: dict[str, Any] | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Execute a function-node's body sandboxed — no Node-RED restart.

        Spawns a `node` subprocess that wraps the body in the same shape NR
        does (async function with `msg, context, flow, global, node, env`),
        mocks the NR runtime surface in-memory, runs for at most `timeout`
        seconds, then returns `{outputs, errors, warns, logs, duration_ms}`.

        `outputs` includes both explicit `return msg;` values and anything
        passed to `node.send(...)` — including from `setTimeout`/`Promise`
        callbacks that fire within the timeout window. Async failures inside
        those callbacks land in `errors` (the original motivation: silent
        `Object.keys(undefined)` inside a `setTimeout`).

        Caveats — v1 limitations:
          * `context`/`flow`/`global` are fresh in-memory stores per call,
            not the real NR persistence.
          * `require()` of function-external modules is not wired up.
          * `node.status()`/`node.done()` are no-ops.
        """
        return await function_runner.run_function(
            flows_file,
            node_id=node_id,
            msg=msg,
            timeout=timeout,
        )

    # ============================================================ #
    # Tier 2 — verification                                          #
    # ============================================================ #

    @write_tool
    def nr_deploy(wait_timeout: float = 30.0) -> dict[str, Any]:
        """Restart the Node-RED systemd service so disk-based flow changes go live.

        Returns when NR's Admin API responds again (or `wait_timeout` elapses,
        in which case `ready` is false in the result). Requires a passwordless
        sudoers entry for `systemctl restart <service>`; see the error message
        for the exact line if the call fails on permissions.

        Only Node-RED restarts. pairflow is a separate process: your MCP
        connection and its tools stay available across the restart. If tools
        seem to disappear afterwards, that is your client, not this restart:
        end the turn and continue in the next one.
        """
        result = service.restart(
            config.node_red.service,
            admin_url=config.node_red.admin_url,
            wait_timeout=wait_timeout,
        )
        # Runtime and disk are back in sync; the next write re-arms the warning.
        armed["value"] = False
        return result

    @tool
    def nr_inject(node_id: str) -> dict[str, Any]:
        """Trigger an inject node via the Admin API.

        Useful right after `nr_deploy` to fire any once-on-boot inject that
        the AI just added — without waiting for the next scheduled tick.
        """
        return nr_admin.inject(config.node_red.admin_url, node_id)

    @tool
    async def nr_tail_debug(
        seconds: float = 5.0,
        filter_substr: str | None = None,
        max_messages: int = 500,
        max_msg_chars: int = 2000,
    ) -> list[dict[str, Any]]:
        """Stream the Node-RED debug sidebar over WebSocket for `seconds`.

        Returns a list of debug records, one per `node.warn()` / msg.payload
        trace that appeared in the window. `filter_substr` narrows to messages
        whose rendered text contains the substring (case-insensitive).

        `max_msg_chars` caps the rendered `msg` field per record (default
        2000); truncated records carry `msg_truncated: true` and the
        original `msg_full_chars` so you can refetch with a higher cap.
        Pass 0 to disable truncation.

        Waiting: this call blocks for `seconds`. Keep it short (≤ 30 s) and
        don't call it in a loop to wait for slow events (device pairing, a
        timer minutes away) — that burns the client's turn time. Ask the
        human, or wait outside the turn.
        """
        return await nr_admin.tail_debug(
            config.node_red.admin_url,
            seconds=seconds,
            filter_substr=filter_substr,
            max_messages=max_messages,
            max_msg_chars=max_msg_chars,
        )

    @tool
    def nr_journal(
        lines: int = 100,
        filter_regex: str | None = None,
        max_bytes: int = 8000,
    ) -> dict[str, Any]:
        """Read recent systemd journal entries for the Node-RED service.

        `filter_regex` is a Python regular expression applied per line.
        The result reports both lines_read (total) and lines_matched
        (after filter) so an over-narrow filter is obvious.

        `max_bytes` (default 8000) caps the total bytes of returned `lines`
        content. When exceeded, the oldest matched lines are dropped and
        `output_truncated: true` + `output_full_bytes` are set. Pass `0`
        to disable.
        """
        return service.journal(
            config.node_red.service,
            lines=lines,
            filter_regex=filter_regex,
            max_bytes=max_bytes,
        )

    @tool
    async def mqtt_sub_collect(
        topic: str,
        seconds: float = 5.0,
        max_messages: int = 100,
        broker: str = "default",
        max_payload_chars: int = 2000,
    ) -> list[dict[str, Any]]:
        """Subscribe to `topic`, collect messages, disconnect.

        Returns when `max_messages` are received or `seconds` elapse,
        whichever comes first. `broker` selects a named broker from the
        Pairflow config; "default" uses [mqtt.default].

        `max_payload_chars` caps decoded payloads per message (default
        2000). Truncated records carry `payload_truncated: true` and the
        original `payload_full_chars`. Pass 0 to disable truncation.

        Waiting: this call blocks for `seconds`. Keep it short (≤ 30 s) and
        don't call it in a loop to wait for slow events (device pairing, a
        timer minutes away) — that burns the client's turn time. Ask the
        human, or wait outside the turn.
        """
        return await mqtt.sub_collect(
            config.broker(broker),
            topic=topic,
            seconds=seconds,
            max_messages=max_messages,
            max_payload_chars=max_payload_chars,
        )

    @tool
    async def mqtt_pub(
        topic: str,
        payload: str,
        retain: bool = False,
        qos: int = 0,
        broker: str = "default",
    ) -> dict[str, Any]:
        """Publish one message and disconnect.

        Useful for test-publishing into a flow ("does this MQTT in trigger
        what I expect?") and for retained-config writes (publish an empty
        retained payload to delete an HA Discovery entry, for example).
        """
        return await mqtt.publish(
            config.broker(broker),
            topic=topic,
            payload=payload,
            retain=retain,
            qos=qos,
        )

    @tool
    async def nr_trace_pipeline(
        trigger_inject: str,
        seconds: float = 5.0,
        expect_topic: str | None = None,
        broker: str = "default",
        filter_substr: str | None = None,
        max_debug: int = 100,
        max_mqtt: int = 100,
        max_msg_chars: int = 2000,
        max_payload_chars: int = 2000,
    ) -> dict[str, Any]:
        """Trigger an inject, watch debug + MQTT in one atomic call.

        Opens the NR debug WebSocket and (if `expect_topic` is given) an
        MQTT subscription BEFORE firing the inject — so reactions cannot
        race the subscription, which is the failure mode of running
        `nr_tail_debug` + `mqtt_sub_collect` + `nr_inject` as parallel tools.

        Returns `{fired_nodes, output_msgs, path_complete, duration_ms,
        inject}`. `fired_nodes` is the debug-sidebar event list (same shape
        as `nr_tail_debug`); `output_msgs` are messages on `expect_topic`
        (same shape as `mqtt_sub_collect`). `path_complete` is true/false
        when `expect_topic` is given (did any message arrive?), null when
        no topic was specified.

        Use this to diagnose "I poke node X, does anything reach topic Y?"
        in one round trip instead of three.

        Waiting: this call blocks for `seconds`. Keep it short (≤ 30 s) and
        don't call it in a loop to wait for slow events (device pairing, a
        timer minutes away) — that burns the client's turn time. Ask the
        human, or wait outside the turn.
        """
        broker_cfg = config.broker(broker) if expect_topic else None
        return await tracing.trace_pipeline(
            admin_url=config.node_red.admin_url,
            trigger_inject=trigger_inject,
            seconds=seconds,
            expect_topic=expect_topic,
            broker=broker_cfg,
            filter_substr=filter_substr,
            max_debug=max_debug,
            max_mqtt=max_mqtt,
            max_msg_chars=max_msg_chars,
            max_payload_chars=max_payload_chars,
        )

    @tool
    async def mqtt_pub_and_observe(
        pub_topic: str,
        pub_payload: str,
        observe_topics: list[str],
        seconds: float = 5.0,
        max_messages: int = 100,
        pub_retain: bool = False,
        pub_qos: int = 0,
        broker: str = "default",
        max_payload_chars: int = 2000,
    ) -> dict[str, Any]:
        """Subscribe to `observe_topics`, then publish, then collect on one
        connection.

        The subscriptions are confirmed (SUBACK) before the publish is sent,
        so a response triggered by the publish cannot race the subscription —
        which is the failure mode you get from calling `mqtt_sub_collect` and
        `mqtt_pub` in parallel. Use this when diagnosing an MQTT pipeline
        where the response can arrive in milliseconds (HA→bridge→device,
        Node-RED function chain, etc.).

        Returns `{published, observed, broker}`. `published` carries
        topic/bytes/qos/retain; `observed` is the list of received messages
        (same shape as `mqtt_sub_collect`).

        Waiting: this call blocks for `seconds`. Keep it short (≤ 30 s) and
        don't call it in a loop to wait for slow events (device pairing, a
        timer minutes away) — that burns the client's turn time. Ask the
        human, or wait outside the turn.
        """
        return await mqtt.pub_and_observe(
            config.broker(broker),
            pub_topic=pub_topic,
            pub_payload=pub_payload,
            observe_topics=observe_topics,
            seconds=seconds,
            max_messages=max_messages,
            pub_retain=pub_retain,
            pub_qos=pub_qos,
            max_payload_chars=max_payload_chars,
        )

    # ============================================================ #
    # Tier 3 — git workflow                                          #
    # ============================================================ #

    def _project_dir():
        pd = config.node_red.project_dir
        if pd is None:
            raise ValueError(
                "No project_dir configured. Add [node_red].project_dir = \"...\" "
                "to your pairflow config to enable git_* tools."
            )
        return pd

    @tool
    def git_status() -> dict[str, Any]:
        """Parsed status of the Node-RED project's git repo.

        Returns branch, ahead/behind counts, and a list of changed paths
        with their two-character porcelain status code (e.g. " M" for
        unstaged-modified, "M " for staged-modified, "??" for untracked).
        """
        return git_ops.status(_project_dir())

    @tool
    def git_diff(
        path: str | None = None,
        staged: bool = False,
        stat: bool = True,
        max_bytes: int = 16_000,
    ) -> dict[str, Any]:
        """Diff of the working tree (or the index, if `staged=True`).

        `stat=True` (default) returns only per-file numstat (added/removed
        line counts) — small even for huge flows.json edits. `stat=False`
        returns the full unified diff, capped at `max_bytes` characters
        (0 disables) with `diff_truncated` / `diff_full_bytes` set on
        oversized responses.

        `path`: restrict to a single file.
        """
        return git_ops.diff(
            _project_dir(),
            path=path,
            staged=staged,
            stat=stat,
            max_bytes=max_bytes,
        )

    @tool
    def git_log(count: int = 10) -> dict[str, Any]:
        """Recent commits in the project repo as structured records."""
        return {"commits": git_ops.log(_project_dir(), count=count)}

    @write_tool
    def git_commit(
        message: str,
        paths: list[str] | None = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """Commit the current work with `message`.

        `paths` given: stage exactly those, then commit. `paths` omitted: commit
        what is staged — and if nothing is staged, all modified tracked files
        (`git add -u`, normally just the flows file) are staged automatically.
        With `allow_empty=False` (default), a no-op commit raises.

        Commits by remote clients get a `Change-Client: <name>` trailer so the
        history shows who made them.
        """
        client = _client()
        return git_ops.commit(
            _project_dir(),
            message=message,
            paths=paths,
            allow_empty=allow_empty,
            stage_tracked_if_empty=True,
            trailer=None if client == change.LOCAL_CLIENT else f"Change-Client: {client}",
        )

    # ============================================================ #
    # Change workflow                                                #
    # ============================================================ #

    def _restart() -> dict[str, Any]:
        result = service.restart(
            config.node_red.service,
            admin_url=config.node_red.admin_url,
            wait_timeout=30.0,
        )
        armed["value"] = False
        return result

    @tool
    def change_status() -> dict[str, Any]:
        """Who holds the active change (if any), which branch is checked out,
        and whether the tracked tree is dirty. Also tells you who you are.

        `state.status` is `free`, `active` or `blocked` (the human ran a rescue
        and reset Node-RED to the base branch; nothing can be changed until
        they release it).
        """
        result = change.status(config.change, _project_dir())
        client = _client()
        result["you"] = client
        result["you_must_use_changes"] = _require_change(client)
        return result

    @tool
    def change_start(name: str, description: str) -> dict[str, Any]:
        """Begin one change: create branch `<prefix><name>` off the up-to-date
        base branch, check it out and take the change lock.

        One change = one coherent piece of work (a feature or fix), not one
        edit. All flow edits, deploys and commits for it happen on this branch;
        Node-RED runs from it while it is checked out. Requires a clean tree on
        the base branch and no other active change.

        `description`: what the change is for and why — goes into the lock
        and, by default, the merge request.
        """
        return change.start(
            config.change,
            _project_dir(),
            _client(),
            name,
            description,
            credentials_file=config.node_red.effective_credentials_file,
        )

    @tool
    def change_submit(title: str, description: str = "") -> dict[str, Any]:
        """Push the change branch and open a merge/pull request into the base
        branch (once; later calls just push new commits). With glab the
        request is set to delete the source branch on merge.

        Everything must be committed (git_commit) first. There is no merge
        tool: the human reviews and merges, then you call change_finish.
        """
        return change.submit(config.change, _project_dir(), _client(), title, description)

    @tool
    def change_finish() -> dict[str, Any]:
        """After the human merged: check out the updated base branch, release
        the lock, and restart Node-RED if the merge result differs from the
        branch that was running. Refused while the branch is not merged.
        """
        return change.finish(
            config.change, _project_dir(), _client(), flows_file, _restart
        )

    @tool
    def change_abort(reason: str) -> dict[str, Any]:
        """Give up the change: keep the work as a commit on the branch, check
        out the base branch, restore credentials to their pre-change state,
        restart Node-RED and release the lock.

        Use when the change cannot be completed or broke something you can't
        fix quickly. The branch stays so the work can be inspected.
        """
        client = _client()
        state = change.read_state(config.change)
        if not state or state.get("status") != "active" or state.get("client") != client:
            raise change.ChangeError("You hold no active change to abort.")
        return change.rescue(
            config.change,
            _project_dir(),
            config.node_red.effective_credentials_file,
            _restart,
            by=client,
            reason=f"abort: {reason}",
            block=False,
        )

    # ============================================================ #
    # Tier 4 — Home Assistant MQTT Discovery helpers                 #
    # ============================================================ #

    @tool
    async def ha_discovery_list(
        component: str | None = None,
        seconds: float = 2.0,
        max_messages: int = 500,
        broker: str = "default",
    ) -> list[dict[str, Any]]:
        """List retained HA MQTT Discovery configs.

        Connects to `broker` (named broker from the Pairflow config),
        subscribes to `homeassistant/<component>/+/config` (and the
        longer `homeassistant/<component>/+/+/config` variant), waits
        `seconds` for the retained flood to arrive, then disconnects.

        Returns one entry per discovered entity with topic, component,
        unique_id, name, device_class, and device identifiers — enough
        to navigate; use ha_discovery_validate for a deeper look at a
        specific entry.
        """
        return await ha_discovery.list_discoveries(
            config.broker(broker),
            component=component,
            seconds=seconds,
            max_messages=max_messages,
        )

    @tool
    async def ha_discovery_validate(
        topic: str,
        seconds: float = 2.0,
        broker: str = "default",
        include_config: bool = False,
    ) -> dict[str, Any]:
        """Validate the retained Discovery config at `topic`.

        Reads the retained payload and runs a minimal shape check:
        valid JSON object, `unique_id` present, topic fields are strings,
        `device` (if present) is an object, and (for known components)
        at least one of the required topic-field groups is set.

        Returns `{valid, errors, warnings, component, entity_id}`. The
        full parsed config is only included when `include_config=True` —
        climate / light configs are large and the validation result is
        usually enough on its own.
        """
        return await ha_discovery.validate_discovery(
            config.broker(broker),
            topic=topic,
            seconds=seconds,
            include_config=include_config,
        )

    return mcp
