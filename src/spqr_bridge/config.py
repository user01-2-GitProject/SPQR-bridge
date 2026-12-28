"""Trusted operator registry: TOML loaded once at server startup and validated strictly."""

from __future__ import annotations

import re
import json
import os
import shutil
import sys
import sysconfig
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

from .paths import paths_overlap

ADAPTERS = ("claude", "codex", "omp", "hermes", "gemini", "droid", "pi")
NO_WRITE_ADAPTERS = frozenset({"hermes", "gemini", "droid", "pi"})
MAX_DELEGATION_LEVEL = 3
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
    delegation: bool = Field(default=False, strict=True)
    delegation_max_level: int = Field(default=MAX_DELEGATION_LEVEL, strict=True, ge=1, le=MAX_DELEGATION_LEVEL)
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
    adapter: Literal["claude", "codex", "omp", "command", "hermes", "gemini", "droid", "pi"]
    binary: Path
    argv: tuple[str, ...] = Field(default=(), max_length=64)
    enabled: bool = False
    allow_write: bool = False
    env_passthrough: list[str] = Field(default_factory=list)
    max_turns: int = Field(default=8, ge=1, le=100)
    max_budget_usd: float | None = Field(default=None, gt=0, le=50)
    # Operator-recorded evidence that a live smoke passed; never set by the bridge itself.
    live_verified: bool = False
    description: str = ""
    # omp only: model pattern passed as --model, and a bubblewrap sandbox that makes the
    # filesystem read-only except the job workspace (and, for write jobs, only that).
    model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
    sandbox: Path | None = None
    sandbox_hide: list[Path] = Field(default_factory=list, max_length=32)
    # omp only: let confined jobs reach services on this computer, such as a local model server.
    local_network: bool = False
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
                raise ValueError(f"env_passthrough entries must be variable NAMES only: {name[:16]!r}")
        return v

    @field_validator("argv")
    @classmethod
    def _bounded_argv(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if any(len(arg) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in arg) for arg in v):
            raise ValueError("argv entries must be at most 4096 characters without control characters")
        if sum(len(arg.encode("utf-8")) for arg in v) > 16384:
            raise ValueError("argv must be at most 16384 UTF-8 bytes")
        return v

    @model_validator(mode="after")
    def _omp_no_write(self) -> "AgentConfig":
        if self.adapter in NO_WRITE_ADAPTERS and self.allow_write:
            raise ValueError(f"{self.adapter} has no enforced file restriction; allow_write is not supported")
        if self.adapter != "omp" and (self.model or self.sandbox or self.sandbox_hide
                                      or self.local_network):
            raise ValueError("model, sandbox, sandbox_hide and local_network are only supported for the omp adapter")
        if self.sandbox is not None and not self.sandbox.is_absolute():
            raise ValueError("sandbox must be an absolute path to bwrap")
        if any(not h.is_absolute() for h in self.sandbox_hide):
            raise ValueError("sandbox_hide entries must be absolute")
        if self.adapter == "omp" and self.allow_write and self.sandbox is None:
            raise ValueError("omp has no enforced file restriction; allow_write needs sandbox = bwrap path")
        if self.adapter == "command" and self.allow_write:
            raise ValueError("command has no validated write restriction; allow_write is not supported")
        if self.adapter != "command" and self.argv:
            raise ValueError("argv is only supported for the command adapter")
        return self


class BridgeConfig(_Strict):
    server: ServerConfig
    agents: dict[str, AgentConfig] = Field(default_factory=dict)
    _config_path: Path | None = PrivateAttr(default=None)

    def runtime_paths(self) -> tuple[Path, ...]:
        paths = [Path(__file__).absolute().parent, Path(sysconfig.get_path("purelib")),
                 Path(sysconfig.get_path("platlib"))]
        if sys.prefix != sys.base_prefix:
            paths.append(Path(sys.prefix))
        if self._config_path is not None:
            paths.append(self._config_path)
        for agent in self.agents.values():
            if agent.enabled:
                paths.append(agent.binary)
                if agent.sandbox is not None:
                    paths.append(agent.sandbox)
        # Protect both a configured name (including symlink components) and its target.
        protected = set()
        links = set()

        def resolved(path: Path) -> Path:
            current = Path(path.anchor)
            for component in path.parts[1:]:
                current /= component
                if current.is_symlink():
                    if current not in links:
                        links.add(current)
                        resolved(current.parent / current.readlink())
                    current = current.resolve()
                elif component == "..":
                    current = current.parent.parent
            return current

        for path in paths:
            protected.add(resolved(path))
        return tuple(sorted(protected | links))

    def check_runtime_roots(self) -> None:
        paths = self.runtime_paths()
        for root in self.server.allowed_roots:
            real_root = root.resolve()
            for path in paths:
                if paths_overlap(real_root, path):
                    raise ConfigError(f"allowed root {root} overlaps protected bridge runtime path {path}")

    @field_validator("agents")
    @classmethod
    def _ids(cls, v: dict[str, AgentConfig]) -> dict[str, AgentConfig]:
        for k in v:
            if not _AGENT_ID.fullmatch(k):
                raise ValueError(f"invalid agent id {k!r}")
        return v


def load_config(path: str | Path) -> BridgeConfig:
    p = Path(path).absolute()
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
        cfg = BridgeConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"config failed validation ({e.error_count()} errors)") from None
    cfg._config_path = p
    cfg.check_runtime_roots()
    return cfg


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
            "allowed_roots": [str(home / "spqr-workspaces")],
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
        cfg.check_runtime_roots()
    except ValidationError as e:
        raise ConfigError(f"default config failed validation ({e.error_count()} errors)") from None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as config_file:
            config_file.write(_render_toml(data))
    except OSError:
        pass
    cfg._config_path = p.absolute()
    return cfg
