"""Pairflow CLI entry point.

Usage:
    pairflow [--config PATH] [--http]

The MCP server speaks over stdio by default — connect it to an MCP client
(Claude Code, Cursor, etc.) via the client's MCP server configuration.

With --http it serves streamable HTTP on [http].host:port/path instead. Every
request then needs a bearer token from [http].clients_file; the token's client
name is the identity the change workflow uses, and HTTP clients always have to
work inside a change (see pairflow.change).
"""

from __future__ import annotations

import argparse
import sys

from .config import load_clients, load_config
from .server import build_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pairflow",
        description="MCP server for AI-assisted Node-RED engineering.",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help="Path to pairflow config (default: $PAIRFLOW_CONFIG or "
             "$XDG_CONFIG_HOME/pairflow/config.toml).",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve streamable HTTP with bearer-token auth instead of stdio.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if not args.http:
            build_server(config).run()
            return 0
        if config.http.clients_file is None:
            raise ValueError("--http needs [http].clients_file in the config")
        clients = load_clients(config.http.clients_file)
        if config.node_red.project_dir is None:
            raise ValueError("--http needs [node_red].project_dir (change workflow)")
    except (FileNotFoundError, ValueError) as exc:
        print(f"pairflow: {exc}", file=sys.stderr)
        return 2

    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    auth = StaticTokenVerifier(
        tokens={tok: {"client_id": name, "scopes": []} for tok, name in clients.items()}
    )
    server = build_server(config, auth=auth)
    server.run(
        transport="http",
        host=config.http.host,
        port=config.http.port,
        path=config.http.path,
        show_banner=False,
        # No server-side session state: a restart of this service (e.g. a
        # pairflow update) does not break connected clients.
        stateless_http=True,
        json_response=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
