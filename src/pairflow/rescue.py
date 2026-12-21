"""pairflow-rescue — the operator's way back to the base branch.

Run it on the Node-RED host (e.g. over ssh) when a change made through
pairflow broke something and can't be fixed together with the agent:

    pairflow-rescue                 # snapshot work, base branch, restart, block
    pairflow-rescue --status        # show lock + checked-out branch
    pairflow-rescue --release       # lift the block after reviewing

It needs only git, the config file and the sudoers entry nr_deploy already
uses; neither the MCP server nor the agent has to be reachable.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import change, service
from .config import load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pairflow-rescue",
        description="Reset the live Node-RED project to its base branch and restart it.",
    )
    parser.add_argument("--config", metavar="PATH", default=None)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="Show state, change nothing.")
    group.add_argument("--release", action="store_true", help="Lift the block after a rescue.")
    parser.add_argument("--reason", default="operator rescue", help="Recorded in the lock.")
    parser.add_argument(
        "--no-block", action="store_true",
        help="Release the lock instead of blocking workflow clients.",
    )
    parser.add_argument("--no-restart", action="store_true", help="Skip the Node-RED restart.")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        project_dir = config.node_red.project_dir
        if project_dir is None:
            raise ValueError("[node_red].project_dir is not configured")
        if args.status:
            result = change.status(config.change, project_dir)
        elif args.release:
            result = change.release(config.change)
        else:
            def restart():
                return service.restart(
                    config.node_red.service,
                    admin_url=config.node_red.admin_url,
                    wait_timeout=60.0,
                )

            result = change.rescue(
                config.change,
                project_dir,
                config.node_red.effective_credentials_file,
                restart,
                by="operator",
                reason=args.reason,
                block=not args.no_block,
                restart=not args.no_restart,
            )
    except (FileNotFoundError, ValueError, change.ChangeError, RuntimeError) as exc:
        print(f"pairflow-rescue: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    restart_info = result.get("restart") if isinstance(result, dict) else None
    if restart_info is not None and not restart_info.get("ready"):
        print("WARNING: Node-RED did not become ready in time", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
