"""Edge process used by the SDK integration tests and the e2e suite.

    python edge_driver.py <nats_url> <machine_id> [full|minimal]
                          [--key-file e2e.key] [--ca ca.pem]

The drivers live in ``tests/edge/driver.py`` (the test-edge simulator):
``full`` runs ``Driver``, which implements every lifecycle hook and the
controllable ``hold``/``stuck``/``fail`` commands; ``minimal`` runs
``MinimalDriver``, which has no hooks, so tests can check behaviour without
pause/resume/reset/estop/abort. Driver calls are logged as ``EXEC <command>``.

``--key-file`` turns on payload encryption with that lab key file and ``--ca``
is the CA for ``tls://`` URLs. Neither is read from the environment.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "tests" / "edge"))

from puda import EdgeNatsClient, EdgeRunner  # noqa: E402

from driver import Driver, MinimalDriver  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a test-edge driver as a PUDA edge.")
    parser.add_argument("url")
    parser.add_argument("machine_id")
    parser.add_argument("kind", nargs="?", choices=("full", "minimal"), default="full")
    parser.add_argument("--key-file", default=None, help="lab key file (payload encryption)")
    parser.add_argument("--ca", default=None, help="CA file for tls:// URLs")
    parser.add_argument("--protocol-version", default=None,
                        help="advertise this protocol_version in pongs ('none' omits it), to test CLI warnings")
    return parser.parse_args(argv)


def _advertise_protocol_version(client: EdgeNatsClient, value: str) -> None:
    original = client._pong_payload

    async def pong() -> dict:
        payload = await original()
        payload.pop("protocol_version", None)
        if value != "none":
            payload["protocol_version"] = value
        return payload

    client._pong_payload = pong


async def main(args: argparse.Namespace) -> None:
    driver = Driver() if args.kind == "full" else MinimalDriver()
    client = EdgeNatsClient(servers=[args.url], machine_id=args.machine_id,
                            ca_file=args.ca, e2e_key_file=args.key_file)
    if args.protocol_version is not None:
        _advertise_protocol_version(client, args.protocol_version)
    runner = EdgeRunner(nats_client=client, machine_driver=driver, host_health=False)
    await runner.connect()
    await runner.run()


if __name__ == "__main__":
    try:
        asyncio.run(main(parse_args(sys.argv[1:])))
    except KeyboardInterrupt:
        pass
