"""Host address discovery for the pong (platform helper, not protocol)."""
import json
import subprocess
import unittest
from unittest.mock import patch

from puda.host_addresses import (
    HostAddresses,
    _local_ipv4,
    _skip_iface,
    _tailscale_addresses,
    discover_host_addresses,
)


def _tailscale_stdout(status) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(status), stderr="")


class HostAddressTests(unittest.TestCase):
    def test_tailscale_status_is_parsed(self):
        for status, expected in [
            ({"Self": {"TailscaleIPs": ["100.99.243.61", "fd7a:115c:a1e0::1"],
                       "DNSName": "host.tailnet.ts.net."}}, ("100.99.243.61", "host.tailnet.ts.net")),
            ({}, (None, None)),
            ({"Self": []}, (None, None)),
            (None, (None, None)),
        ]:
            with patch("puda.host_addresses.subprocess.run", return_value=_tailscale_stdout(status)):
                self.assertEqual(_tailscale_addresses(), expected, status)

    def test_cgnat_default_route_falls_back_to_a_lan_interface(self):
        for name, skipped in [("lo", True), ("tailscale0", True), ("docker0", True), ("br-abc", True),
                              ("veth123", True), ("tun0", True), ("enp1s0", False), ("wlo1", False)]:
            self.assertEqual(_skip_iface(name), skipped, name)
        with patch("puda.host_addresses._default_route_ipv4", return_value="192.168.1.10"):
            self.assertEqual(_local_ipv4(), "192.168.1.10")
        interfaces = [("tailscale0", "100.99.243.61"), ("wlo1", "100.64.1.1"), ("lo", "127.0.0.1"),
                      ("enp1s0", "172.31.8.193")]
        with (
            patch("puda.host_addresses._default_route_ipv4", return_value="100.99.243.61"),
            patch("puda.host_addresses._interface_ipv4s", return_value=interfaces),
        ):
            self.assertEqual(_local_ipv4(), "172.31.8.193")

    def test_local_ip_is_dropped_when_it_is_the_tailscale_ip(self):
        for local, expected_local in (("100.1.2.3", None), ("192.168.1.10", "192.168.1.10")):
            with (
                patch("puda.host_addresses._tailscale_addresses", return_value=("100.1.2.3", "host.ts.net")),
                patch("puda.host_addresses._local_ipv4", return_value=local),
            ):
                self.assertEqual(
                    discover_host_addresses(),
                    HostAddresses(local_ip=expected_local, tailscale_ip="100.1.2.3", magicdns="host.ts.net"),
                )

    def test_discovery_errors_are_survived(self):
        with patch("puda.host_addresses._tailscale_addresses", side_effect=RuntimeError("boom")):
            self.assertEqual(discover_host_addresses(), HostAddresses())
        for error in (FileNotFoundError, subprocess.TimeoutExpired(cmd="tailscale", timeout=1)):
            with patch("puda.host_addresses.subprocess.run", side_effect=error):
                self.assertEqual(_tailscale_addresses(), (None, None))


if __name__ == "__main__":
    unittest.main()
