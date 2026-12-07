"""ReductStore-specific unit tests (no broker or database). Storage, validation,
delivery, E2EE and stream behaviour shared by all loggers is tested against a
real nats-server and ReductStore by services/logger/contract."""
import base64
import datetime as dt
import importlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from reduct import ReductError

with patch("dotenv.load_dotenv", return_value=False):
    main = importlib.import_module("main")

from reduct_client import ReductClient  # noqa: E402


def plain_config(**kw):
    return main.Config(servers=["nats://127.0.0.1:14222"], encrypted=False, connect_options={}, **kw)


def make_service(config=None):
    return main.LoggerService(config or plain_config())


async def test_reduct_client_omits_empty_labels():
    client = ReductClient("http://unused", "t", "b")
    client._bucket = SimpleNamespace(write=AsyncMock())
    await client.write("commands", b"{}", 1_767_225_600_123_456_789,
                       {"command_id": None, "run_id": "", "machine_id": "first"})
    call = client._bucket.write.await_args
    assert call.kwargs["labels"] == {"machine_id": "first", "event_ns": "1767225600123456789"}
    assert call.kwargs["timestamp"] == 1_767_225_600_123_456


async def test_finish_never_replies_to_core_messages():
    service = make_service()
    msg = SimpleNamespace(reply="_INBOX.cli.1", ack=AsyncMock(), nak=AsyncMock(), term=AsyncMock())
    for action in ("ack", "nak", "term"):
        await service._finish(msg, action)
    msg.ack.assert_not_awaited(); msg.nak.assert_not_awaited(); msg.term.assert_not_awaited()


async def test_write_once_other_errors_propagate():
    client = ReductClient("http://unused", "t", "b")
    client._bucket = SimpleNamespace(write=AsyncMock(side_effect=ReductError(500, "boom")))
    with pytest.raises(ReductError):
        await client.write_once("entities", b"{}", 1_796_292_001_123_456_789, {"entity_id": "puda:A"},
                                ("entity_id",))


def write_ca(path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


@pytest.fixture
def keyed_env(tmp_path, monkeypatch):
    ca, key = tmp_path / "ca.pem", tmp_path / "e2e.key"
    write_ca(ca)
    key.write_text("encrypt=" + base64.b64encode(os.urandom(32)).decode() + "\n")
    key.chmod(0o600)
    monkeypatch.setenv("NATS_SERVERS", "tls://127.0.0.1:14222,tls://127.0.0.1:14223")
    monkeypatch.setenv("PUDA_NATS_CA", str(ca))
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", str(key))
    return key


def test_plaintext_config_when_both_unset(monkeypatch):
    monkeypatch.setenv("NATS_SERVERS", "nats://a:4222, nats://b:4222")
    monkeypatch.delenv("PUDA_NATS_CA", raising=False)
    monkeypatch.delenv("PUDA_E2E_KEY_FILE", raising=False)
    config = main.Config.from_env()
    assert config.servers == ["nats://a:4222", "nats://b:4222"]
    assert not config.encrypted and not config.context.enabled() and config.connect_options == {}


def test_e2e_config(keyed_env):
    config = main.Config.from_env()
    assert config.encrypted and config.context.enabled()
    assert "tls" in config.connect_options


@pytest.mark.parametrize("env", [
    {"NATS_SERVERS": "nats://a:4222", "PUDA_NATS_CA": "/tmp/ca.pem"},
    {"NATS_SERVERS": "nats://a:4222", "PUDA_E2E_KEY_FILE": "/tmp/e2e.key"},
    {"NATS_SERVERS": "tls://a:4222"},
    {"NATS_SERVERS": ""},
])
def test_config_errors(monkeypatch, env):
    for name in ("NATS_SERVERS", "PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        main.Config.from_env()


def test_keyed_config_rejects_nats_scheme(keyed_env, monkeypatch):
    monkeypatch.setenv("NATS_SERVERS", "tls://a:4222,nats://b:4222")
    with pytest.raises(ValueError, match="tls://"):
        main.Config.from_env()
