"""Shipped manifests agree with each other and the package."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def test_gemini_extension_manifest():
    m = _load("gemini-extension.json")
    assert m["name"] == "spqr-bridge"
    server = m["mcpServers"]["spqr-bridge"]
    assert server["command"] == "uv"
    assert "--locked" in server["args"]
    assert "${extensionPath}" in server["args"]
    assert (ROOT / m["contextFileName"]).exists()


def test_openai_plugin_manifests():
    plugin = _load("plugin.json")
    codex = _load(".codex-plugin/plugin.json")
    gemini = _load("gemini-extension.json")
    assert plugin["name"] == codex["name"] == gemini["name"] == "spqr-bridge"
    assert plugin["version"] == codex["version"] == gemini["version"]
    assert plugin["extensions"]["com.openai"]["requires_local_executor"] is True
    assert codex["requires_local_executor"] is True
    assert (ROOT / codex["interface"]["logo"].removeprefix("./")).exists()
    interface = plugin["extensions"]["com.openai"]["interface"]
    assert len(interface["displayName"]) <= 30
    assert len(interface["shortDescription"]) <= 30
    assert (ROOT / interface["logo"].removeprefix("./")).exists()
    review = plugin["extensions"]["com.openai"]["review"]
    assert len(review["test_cases"]["positive"]) == 5
    assert len(review["test_cases"]["negative"]) == 3


def test_every_manifest_icon_path_exists():
    icons = [
        _load(".codex-plugin/plugin.json")["interface"]["logo"],
        _load("plugin.json")["extensions"]["com.openai"]["interface"]["logo"],
    ]
    for icon in icons:
        assert (ROOT / icon.removeprefix("./")).is_file()


def test_mcp_server_entries_are_local_stdio():
    for rel in ("mcp.json", ".mcp.json"):
        server = _load(rel)["mcpServers"]["spqr-bridge"]
        assert server["command"] == "uv"
        assert "--locked" in server["args"]
        assert "${PLUGIN_ROOT}" in server["args"]
    assert _load("mcp.json")["mcpServers"]["spqr-bridge"]["type"] == "stdio"
