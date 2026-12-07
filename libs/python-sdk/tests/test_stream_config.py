"""The streams the edge creates match the provisioned configs (D-7)."""
import json
from pathlib import Path

from puda.edge_nats_client import _STREAM_DEFAULTS

STREAMS_DIR = Path(__file__).resolve().parents[3] / "infra" / "nats" / "jetstream" / "streams"


def test_edge_defaults_match_the_provisioned_configs():
    assert _STREAM_DEFAULTS
    for name, defaults in _STREAM_DEFAULTS.items():
        provisioned = json.loads((STREAMS_DIR / f"{name}.json").read_text())
        assert {k: provisioned.get(k) for k in defaults} == defaults, name
