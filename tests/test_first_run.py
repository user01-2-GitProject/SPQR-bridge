"""Missing configuration files get safe generated defaults."""

import shutil

from spqr_bridge.config import load_config, load_or_create_config


def _fake_which(monkeypatch, present):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in present else None)


def test_missing_config_is_created_with_safe_defaults(tmp_path, monkeypatch):
    _fake_which(monkeypatch, {"claude", "codex", "omp", "hermes"})
    path = tmp_path / "config" / "bridge.local.toml"
    cfg = load_or_create_config(path)
    assert path.exists()
    assert set(cfg.agents) == {"claude", "codex", "omp", "hermes"}
    assert cfg.agents["claude"].enabled is True
    assert cfg.agents["codex"].enabled is True
    assert cfg.agents["omp"].enabled is False
    assert cfg.agents["hermes"].enabled is False
    assert all(a.allow_write is False for a in cfg.agents.values())
    assert all(a.live_verified is False for a in cfg.agents.values())
    assert cfg.agents["claude"].max_budget_usd is not None
    assert load_config(path) == cfg


def test_existing_config_is_never_overwritten(tmp_path, monkeypatch):
    _fake_which(monkeypatch, {"claude"})
    path = tmp_path / "bridge.local.toml"
    first = load_or_create_config(path)
    edited = path.read_text().replace("enabled = true", "enabled = false")
    path.write_text(edited)
    second = load_or_create_config(path)
    assert path.read_text() == edited
    assert second.agents["claude"].enabled is False
    assert first.agents["claude"].enabled is True


def test_no_agents_installed_still_starts(tmp_path, monkeypatch):
    _fake_which(monkeypatch, set())
    cfg = load_or_create_config(tmp_path / "bridge.local.toml")
    assert cfg.agents == {}


def test_unwritable_config_location_still_starts(tmp_path, monkeypatch):
    _fake_which(monkeypatch, {"claude"})
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    cfg = load_or_create_config(blocker / "bridge.local.toml")
    assert cfg.agents["claude"].enabled is True


def test_dangling_config_symlink_is_not_followed(tmp_path, monkeypatch):
    _fake_which(monkeypatch, {"claude"})
    target = tmp_path / "missing.toml"
    path = tmp_path / "bridge.local.toml"
    path.symlink_to(target)
    load_or_create_config(path)
    assert not target.exists()
    assert path.is_symlink()
