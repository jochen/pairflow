# Change workflow and rescue

Node-RED runs straight from the project's working tree: whatever branch is
checked out is the running system. Once more than one agent can edit flows —
or an agent works without a human watching every step — that needs rules.
Pairflow enforces them itself instead of relying on the agent's discipline.

## Rules

* **One change at a time.** `change_start(name, description)` creates
  `<branch_prefix><name>` from the base branch (which must be clean and equal
  to `<remote>/<base>`) and takes a lock. A change is one coherent piece of
  work, not one edit.
* **Writes only inside your own change.** For workflow clients, the mutating
  tools — `nr_add_node`, `nr_update_node`, `nr_delete_node`, `nr_wire`,
  `nr_unwire`, `nr_apply`, `nr_set_credentials`, `nr_delete_credentials`, `nr_deploy`,
  `git_commit` — are refused unless the caller holds the lock and its branch
  is checked out. Reads, function sandboxing, debug/journal and MQTT tools are
  not restricted.
* **Merging is human.** `change_submit(title, description)` pushes the branch
  and opens a merge/pull request (`mr_tool = "glab" | "gh"`). There is no merge
  tool. After the merge, `change_finish()` checks out the updated base branch,
  restarts Node-RED if the merge result differs from what ran, and frees the
  lock.
* **Giving up is cheap.** `change_abort(reason)` keeps the work as a commit on
  the branch, returns to the base branch, restores the credential file to its
  state at `change_start`, restarts Node-RED and frees the lock.

Who must follow the rules: every HTTP client (identified by its token), and
the local stdio client only with `local_require_change = true`. A local client
that writes while someone else holds a change gets a `change_warning` in the
result.

## Attribution

`git_commit` by an HTTP client appends a `Change-Client: <name>` trailer, so
`git log --format='%(trailers:key=Change-Client,valueonly)'` shows which agent
made a commit even when all commits share the host's git identity. Without
`paths`, `git_commit` stages the modified tracked files when nothing is staged.

## Rescue

When a change breaks something and can't be fixed together with the agent,
the operator runs on the Node-RED host:

```bash
pairflow-rescue              # back to base branch + restart, then block
pairflow-rescue --status     # what is going on
pairflow-rescue --release    # after review: let workflow clients work again
```

`pairflow-rescue` first sets the lock to *blocked* (so no workflow client
writes in between), aborts half-done merges/rebases, saves uncommitted work
(as a commit on the change branch, or `git stash` on the base branch), checks
out the base branch, restores the credential file from the change-start
snapshot (the replaced file is kept as `*.rescue-<ts>.bak`) and restarts
Node-RED. It needs neither the MCP server nor the agent. Nothing is deleted:
the change branch stays for inspection.

While blocked, workflow clients can read but not change anything, and
`change_start` is refused, until `--release`.

## Running the HTTP server

```bash
pairflow --http   # uses [http] and [http].clients_file from the config
```

The HTTP server is stateless (no server-side MCP sessions), so restarting it —
e.g. after updating pairflow — does not break connected clients.

Bind it to the LAN address only. The token is no replacement for network
security — it identifies the client so the rules above apply to it.
