"""NATS/E2EE configuration rules of the Postgres logger. Storage, delivery, E2EE,
stream and schema behaviour is tested against a real PostgreSQL by
services/logger/contract."""

import base64
import os

import pytest

from main import NatsConfig


def key_file(tmp_path, name="e2e.key"):
    path = tmp_path / name
    path.write_text("encrypt=" + base64.b64encode(os.urandom(32)).decode() + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def env(monkeypatch):
    for var in ("NATS_SERVERS", "PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_plaintext_and_e2ee_modes(env, tmp_path):
    env.setenv("NATS_SERVERS", "nats://a:4222, nats://b:4222")
    cfg = NatsConfig.from_env()
    assert cfg.servers == ["nats://a:4222", "nats://b:4222"] and not cfg.encrypted
    ca, key = key_file(tmp_path, "ca.pem"), key_file(tmp_path)
    env.setenv("NATS_SERVERS", "tls://a:4222")
    env.setenv("PUDA_NATS_CA", str(ca))
    env.setenv("PUDA_E2E_KEY_FILE", str(key))
    cfg = NatsConfig.from_env()
    assert cfg.encrypted and cfg.ca_file == str(ca) and cfg.e2e_key_file == str(key)


@pytest.mark.parametrize("servers, ca, key, error", [
    (None, None, None, "NATS_SERVERS"),
    ("tls://a:4222", "key", None, "both"),
    ("tls://a:4222", None, "key", "both"),
    ("nats://a:4222,tls://b:4222", None, None, "nats://"),
    ("nats://a:4222", "key", "key", "tls://"),
    ("tls://a:4222", "missing", "key", "existing files"),
    ("tls://a:4222", "key", "bad", "valid encrypt key"),
])
def test_invalid_configuration_is_a_startup_error(env, tmp_path, servers, ca, key, error):
    files = {"key": str(key_file(tmp_path)), "missing": str(tmp_path / "missing.pem")}
    bad = tmp_path / "bad.key"
    bad.write_text("nonsense\n")
    files["bad"] = str(bad)
    for name, value in (("NATS_SERVERS", servers), ("PUDA_NATS_CA", files.get(ca)),
                        ("PUDA_E2E_KEY_FILE", files.get(key))):
        if value:
            env.setenv(name, value)
    with pytest.raises(ValueError, match=error):
        NatsConfig.from_env()
