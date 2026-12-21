"""Configuration loading for Pairflow.

The config file is TOML. Resolution order:

  1. The path passed via --config / load_config(path=...).
  2. $PAIRFLOW_CONFIG.
  3. $XDG_CONFIG_HOME/pairflow/config.toml (or ~/.config/pairflow/config.toml).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class NodeRedConfig:
    flows_file: Path
    admin_url: str = "http://localhost:1880"
    service: str = "nodered"
    project_dir: Path | None = None
    # After the first flow-mutating write since the last deploy, fire one
    # Admin-API `reload` so the runtime revision advances past what any open
    # editor holds. That arms the editor's "flows changed in the background"
    # warning and the 409 version-mismatch guard early — protecting in-progress
    # disk edits from being overwritten by a human deploy if this session ends
    # before nr_deploy. See nr_admin.reload. Set false to keep the old
    # behaviour (warning only appears after nr_deploy / restart).
    eager_reload: bool = True
    # Node-RED user directory (where settings.js and .config*.json live).
    # When None, callers default to ~/.node-red.
    user_dir: Path | None = None
    # Explicit path to the credential store file.  When None, it is derived
    # the way Node-RED itself derives it (see effective_credentials_file).
    # Set this explicitly when Node-RED projects mode is active — then the
    # cred file lives inside the active project directory, not the user dir.
    credentials_file: Path | None = None

    @property
    def effective_user_dir(self) -> Path:
        """Node-RED user directory, defaulting to ~/.node-red."""
        return self.user_dir or Path.home() / ".node-red"

    @property
    def effective_credentials_file(self) -> Path:
        """Credential-store path, derived the way Node-RED derives it.

        Node-RED (``storage/localfilesystem/projects/index.js``) computes the
        cred file as ``userDir / (basename(flowFile, ext) + "_cred" + ext)`` —
        i.e. in the **user directory**, using only the flows file's *basename*,
        NOT in the flows file's own directory.  This matters when ``flows_file``
        points into a project folder (e.g.
        ``~/.node-red/projects/foo/flows_foo.json``): the cred file is still
        ``~/.node-red/flows_foo_cred.json``.

        With Node-RED *projects mode* active the cred file lives inside the
        project dir instead; set ``credentials_file`` explicitly for that case.
        """
        if self.credentials_file is not None:
            return self.credentials_file
        ff = self.flows_file
        return self.effective_user_dir / (ff.stem + "_cred" + ff.suffix)


@dataclass(frozen=True, slots=True)
class BrokerConfig:
    host: str
    port: int = 1883
    username: str | None = None
    password_env: str | None = None  # name of env var holding the password

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env) if self.password_env else None


@dataclass(frozen=True, slots=True)
class TelemetryConfig:
    """Optional per-call usage logging — disabled by default.

    When `usage_log` is true, every MCP tool call appends one JSON line to
    `usage_log_path` (default: $XDG_STATE_HOME/pairflow/usage.jsonl, i.e.
    ~/.local/state/pairflow/usage.jsonl). See `pairflow.usage_log` for the
    record shape.
    """
    usage_log: bool = False
    usage_log_path: Path | None = None


@dataclass(frozen=True, slots=True)
class ChangeConfig:
    """Branch-per-change workflow (see `pairflow.change`).

    A *change* is one unit of work on its own git branch in the live project
    directory. Clients that must follow the workflow (every remote client; the
    local stdio client only if `local_require_change`) can only mutate flows,
    credentials, commit or deploy while they hold the active change.
    """
    base_branch: str = "main"
    branch_prefix: str = "change/"
    remote: str = "origin"
    # How change_submit opens the merge/pull request: "glab", "gh" or "none".
    mr_tool: str = "none"
    # Where the change lock + credential snapshot live.
    # Default: $XDG_STATE_HOME/pairflow (i.e. ~/.local/state/pairflow).
    state_dir: Path | None = None
    local_require_change: bool = False

    @property
    def effective_state_dir(self) -> Path:
        if self.state_dir is not None:
            return self.state_dir
        xdg = os.environ.get("XDG_STATE_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "state"
        return base / "pairflow"


@dataclass(frozen=True, slots=True)
class HttpConfig:
    """Streamable-HTTP transport (`pairflow --http`).

    Every request needs a bearer token from `clients_file`; the token's client
    name is the identity the change workflow uses. Anonymous access is never
    offered.
    """
    host: str = "127.0.0.1"
    port: int = 8770
    path: str = "/mcp"
    clients_file: Path | None = None


@dataclass(frozen=True, slots=True)
class Config:
    node_red: NodeRedConfig
    brokers: dict[str, BrokerConfig] = field(default_factory=dict)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    change: ChangeConfig = field(default_factory=ChangeConfig)
    http: HttpConfig = field(default_factory=HttpConfig)

    def broker(self, name: str = "default") -> BrokerConfig:
        try:
            return self.brokers[name]
        except KeyError as exc:
            raise KeyError(
                f"No broker named {name!r} in config; available: {sorted(self.brokers)}"
            ) from exc


def _default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "pairflow" / "config.toml"


def resolve_config_path(explicit: str | os.PathLike | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    env = os.environ.get("PAIRFLOW_CONFIG")
    if env:
        return Path(env).expanduser()
    return _default_config_path()


def load_config(path: str | os.PathLike | None = None) -> Config:
    config_path = resolve_config_path(path)
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Pairflow config not found at {config_path}. "
            "Create it (see examples/config.example.toml) or pass --config."
        )

    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    nr_raw = raw.get("node_red")
    if not nr_raw or "flows_file" not in nr_raw:
        raise ValueError(
            f"Config {config_path} is missing required [node_red] table with flows_file."
        )

    nr = NodeRedConfig(
        flows_file=Path(nr_raw["flows_file"]).expanduser(),
        admin_url=nr_raw.get("admin_url", "http://localhost:1880"),
        service=nr_raw.get("service", "nodered"),
        project_dir=(
            Path(nr_raw["project_dir"]).expanduser()
            if nr_raw.get("project_dir")
            else None
        ),
        eager_reload=bool(nr_raw.get("eager_reload", True)),
        user_dir=(
            Path(nr_raw["user_dir"]).expanduser()
            if nr_raw.get("user_dir")
            else None
        ),
        credentials_file=(
            Path(nr_raw["credentials_file"]).expanduser()
            if nr_raw.get("credentials_file")
            else None
        ),
    )

    brokers: dict[str, BrokerConfig] = {}
    for name, b in (raw.get("mqtt") or {}).items():
        brokers[name] = BrokerConfig(
            host=b["host"],
            port=int(b.get("port", 1883)),
            username=b.get("username"),
            password_env=b.get("password_env"),
        )

    tel_raw = raw.get("telemetry") or {}
    telemetry = TelemetryConfig(
        usage_log=bool(tel_raw.get("usage_log", False)),
        usage_log_path=(
            Path(tel_raw["usage_log_path"]).expanduser()
            if tel_raw.get("usage_log_path")
            else None
        ),
    )

    ch_raw = raw.get("change") or {}
    mr_tool = ch_raw.get("mr_tool", "none")
    if mr_tool not in ("glab", "gh", "none"):
        raise ValueError(f"[change].mr_tool must be glab, gh or none, not {mr_tool!r}")
    change = ChangeConfig(
        base_branch=ch_raw.get("base_branch", "main"),
        branch_prefix=ch_raw.get("branch_prefix", "change/"),
        remote=ch_raw.get("remote", "origin"),
        mr_tool=mr_tool,
        state_dir=(
            Path(ch_raw["state_dir"]).expanduser() if ch_raw.get("state_dir") else None
        ),
        local_require_change=bool(ch_raw.get("local_require_change", False)),
    )

    http_raw = raw.get("http") or {}
    http = HttpConfig(
        host=http_raw.get("host", "127.0.0.1"),
        port=int(http_raw.get("port", 8770)),
        path=http_raw.get("path", "/mcp"),
        clients_file=(
            Path(http_raw["clients_file"]).expanduser()
            if http_raw.get("clients_file")
            else None
        ),
    )

    return Config(
        node_red=nr, brokers=brokers, telemetry=telemetry, change=change, http=http
    )


def load_clients(path: Path) -> dict[str, str]:
    """Read the HTTP clients file and return ``{token: client_name}``.

    Format (TOML, keep it chmod 600)::

        [clients.some-agent]
        token = "long random string"
    """
    if not path.is_file():
        raise FileNotFoundError(f"HTTP clients file not found: {path}")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    out: dict[str, str] = {}
    for name, entry in (raw.get("clients") or {}).items():
        token = (entry or {}).get("token", "")
        if not isinstance(token, str) or len(token) < 24:
            raise ValueError(f"client {name!r}: token missing or shorter than 24 chars")
        if name == "local":
            raise ValueError("client name 'local' is reserved for the stdio transport")
        if token in out:
            raise ValueError(f"client {name!r}: token already used by {out[token]!r}")
        out[token] = name
    if not out:
        raise ValueError(f"No [clients.<name>] entries in {path}")
    return out
