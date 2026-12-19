"""Trusted operator registry: TOML loaded once at server startup and validated strictly."""

import json
import re
import shutil
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ADAPTERS = ("claude", "codex", "omp", "hermes", "gemini", "droid", "pi")
# Adapters with no enforced separation between read and write: allow_write is rejected.
NO_WRITE_ADAPTERS = frozenset({"omp", "hermes", "gemini", "droid", "pi"})
_MAX_CONFIG_BYTES = 1024 * 1024
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_AGENT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class ConfigError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerConfig(_Strict):
    state_dir: Path
    allowed_roots: list[Path] = Field(min_length=1)
    max_concurrency: int = Field(default=2, ge=1, le=8)
    max_pending: int = Field(default=8, ge=1, le=64)
    default_timeout_seconds: int = Field(default=600, ge=1)
    max_timeout_seconds: int = Field(default=1800, ge=1, le=4 * 3600)
    max_output_bytes: int = Field(default=2_000_000, ge=1024)
    snippet_bytes: int = Field(default=16_000, ge=256, le=200_000)
    retain_jobs: int = Field(default=200, ge=10, le=10_000)
    kill_grace_seconds: float = Field(default=3.0, gt=0, le=30)

    @field_validator("state_dir")
    @classmethod
    def _abs_state(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("state_dir must be absolute")
        return v

    @field_validator("allowed_roots")
    @classmethod
    def _abs_roots(cls, v: list[Path]) -> list[Path]:
        out = []
        for r in v:
            if not r.is_absolute():
                raise ValueError(f"allowed root must be absolute: {r}")
            if r.resolve() == Path("/"):
                raise ValueError("allowed root may not be /")
            out.append(r.resolve())
        return out

    @model_validator(mode="after")
    def _state_outside_roots(self) -> "ServerConfig":
        # A project-local state dir inside a root is allowed (workspaces inside it are rejected at
        # launch), but a root may never be the state dir or live inside it.
        state = self.state_dir.resolve()
        for r in self.allowed_roots:
            if r == state or r.is_relative_to(state):
                raise ValueError("an allowed root must not be inside the state_dir")
        if self.default_timeout_seconds > self.max_timeout_seconds:
            raise ValueError("default_timeout_seconds exceeds max_timeout_seconds")
        return self


class AgentConfig(_Strict):
    adapter: Literal["claude", "codex", "omp", "hermes", "gemini", "droid", "pi"]
    binary: Path
    enabled: bool = False
    allow_write: bool = False
    env_passthrough: list[str] = Field(default_factory=list)
    max_turns: int = Field(default=8, ge=1, le=100)
    max_budget_usd: float | None = Field(default=None, gt=0, le=50)
    # Operator-recorded evidence that a live smoke passed; never set by the bridge itself.
    live_verified: bool = False
    description: str = ""
    # Hermes only: the worker profile each task runs under (optional, ignored by other adapters).
    profile: str | None = Field(default=None, max_length=64)

    @field_validator("binary")
    @classmethod
    def _abs_binary(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("binary must be an absolute path")
        return v

    @field_validator("env_passthrough")
    @classmethod
    def _env_names(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError("env_passthrough entries must be variable NAMES only")
        return v

    @model_validator(mode="after")
    def _no_write_adapter(self) -> "AgentConfig":
        if self.adapter in NO_WRITE_ADAPTERS and self.allow_write:
            raise ValueError(f"{self.adapter} has no enforced file restriction; allow_write is not supported")
        return self


class BridgeConfig(_Strict):
    server: ServerConfig
    agents: dict[str, AgentConfig] = Field(default_factory=dict)

    @field_validator("agents")
    @classmethod
    def _ids(cls, v: dict[str, AgentConfig]) -> dict[str, AgentConfig]:
        for k in v:
            if not _AGENT_ID.fullmatch(k):
                raise ValueError("invalid agent id")
        return v


def load_config(path: str | Path) -> BridgeConfig:
    p = Path(path)
    try:
        with p.open("rb") as config_file:
            raw = config_file.read(_MAX_CONFIG_BYTES + 1)
    except OSError:
        raise ConfigError(f"cannot read config {p}") from None
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ConfigError("config exceeds 1 MiB")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError("config must be UTF-8") from None
    except tomllib.TOMLDecodeError:
        raise ConfigError("config is not valid TOML") from None
    try:
        return BridgeConfig.model_validate(data)
    except ValidationError as e:
        # Pydantic details include raw values and arbitrary key names. Startup errors
        # can be captured by MCP client logs, so report only the trusted error count.
        raise ConfigError(f"config failed validation ({e.error_count()} errors)") from None


def _default_config_data() -> dict:
    home = Path.home()
    agents = {}
    for adapter in ADAPTERS:
        found = shutil.which(adapter)
        if found is None:
            continue
        entry = {
            "adapter": adapter,
            "binary": str(Path(found).resolve()),
            "enabled": adapter not in {"omp", "hermes"},
            "allow_write": False,
        }
        if adapter == "claude":
            entry["max_budget_usd"] = 0.50
        agents[adapter] = entry
    return {
        "server": {
            "state_dir": str(home / ".local" / "state" / "spqr-bridge"),
            "allowed_roots": [str(home)],
        },
        "agents": agents,
    }


def _render_toml(data: dict) -> str:
    lines = [
        "# Generated on first run. Edit freely; the bridge never overwrites this file.",
        "# No secrets belong here: each agent CLI keeps its own sign-in.",
        "",
        "[server]",
        f"state_dir = {json.dumps(data['server']['state_dir'])}",
        f"allowed_roots = [{', '.join(json.dumps(r) for r in data['server']['allowed_roots'])}]",
    ]
    for agent_id, entry in data["agents"].items():
        lines += ["", f"[agents.{agent_id}]"]
        for key, value in entry.items():
            rendered = json.dumps(value) if isinstance(value, str) else str(value).lower()
            lines.append(f"{key} = {rendered}")
    return "\n".join(lines) + "\n"


def load_or_create_config(path: str | Path) -> BridgeConfig:
    p = Path(path)
    if p.exists():
        return load_config(p)
    data = _default_config_data()
    try:
        cfg = BridgeConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"default config failed validation ({e.error_count()} errors)") from None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_render_toml(data), encoding="utf-8")
    except OSError:
        pass
    return cfg
