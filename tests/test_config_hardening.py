import io
from pathlib import Path
from unittest.mock import patch

import pytest

from spqr_bridge.config import ConfigError, _MAX_CONFIG_BYTES, load_config

BASE = b'[server]\nstate_dir="/tmp/state"\nallowed_roots=["/tmp/work"]\n'


def load(raw):
    with patch.object(Path, "open", return_value=io.BytesIO(raw)):
        return load_config("/fixture")


def test_normal_config():
    assert load(BASE).server.allowed_roots == [Path("/tmp/work")]


def test_bounded_config_read():
    stream = io.BytesIO(b" " * (_MAX_CONFIG_BYTES + 2))
    with patch.object(Path, "open", return_value=stream), patch.object(stream, "read", wraps=stream.read) as read:
        with pytest.raises(ConfigError, match="exceeds 1 MiB"):
            load_config("/fixture")
        read.assert_called_once_with(_MAX_CONFIG_BYTES + 1)


@pytest.mark.parametrize("raw, message", [
    (BASE + b'unknown="fixture-value"\n', "failed validation"),
    (b'private-fixture malformed\n', "not valid TOML"),
    (b'\xff', "must be UTF-8"),
])
def test_safe_config_diagnostics(raw, message):
    with pytest.raises(ConfigError, match=message) as raised:
        load(raw)
    assert "fixture-value" not in str(raised.value)
    assert "private-fixture" not in str(raised.value)


@pytest.mark.parametrize("key, env", [("test\\n", "NORMAL"), ("test", "NORMAL\\n")])
def test_identifier_rejects_trailing_newline(key, env):
    raw = BASE + f'[agents."{key}"]\nadapter="codex"\nbinary="/bin/echo"\nenv_passthrough=["{env}"]\n'.encode()
    with pytest.raises(ConfigError, match="failed validation"):
        load(raw)
