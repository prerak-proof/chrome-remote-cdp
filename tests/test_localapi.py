#!/usr/bin/env python3
"""Unit tests for the controller's tailscaled LocalAPI reporting.

Covers the pure helpers behind the /health `tailscale` block:
parse_localapi_status() (LocalAPI /status JSON -> flat fields) and
tailscale_mode() (interface address + LocalAPI state -> the health
mode), plus ListenerManager.info() for the userspace/unknown
shapes with the LocalAPI state injected.

Run: python3 -m unittest discover -s tests -v
Standard library only.
"""

import os
import sys
import threading
import unittest

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, REPO_ROOT)

import controller  # noqa: E402
from controller import (  # noqa: E402
    ListenerManager,
    parse_localapi_status,
    tailscale_mode,
)

# Fixture /status documents, shaped like tailscaled's real LocalAPI
# responses (trimmed to the fields the controller reads). The IPv4
# is the NAS's address, as example data only.
RUNNING_V4_V6 = {
    "Version": "1.74.0",
    "BackendState": "Running",
    "TailscaleIPs": ["100.82.146.46", "fd7a:115c:a1e0::9701:2345"],
    "Self": {"DNSName": "nas.example.ts.net."},
}
RUNNING_V6_ONLY = {
    "Version": "1.74.0",
    "BackendState": "Running",
    "TailscaleIPs": ["fd7a:115c:a1e0::9701:2345"],
    "Self": {"DNSName": "nas.example.ts.net."},
}
NEEDS_LOGIN = {
    "Version": "1.74.0",
    "BackendState": "NeedsLogin",
    "Self": {"DNSName": "nas.example.ts.net."},
}


class ParseLocalapiStatus(unittest.TestCase):
    def test_running_with_v4_and_v6(self):
        parsed = parse_localapi_status(RUNNING_V4_V6)
        self.assertEqual(parsed["backend_state"], "Running")
        self.assertEqual(parsed["address"], "100.82.146.46")
        # Trailing dot stripped.
        self.assertEqual(parsed["dns_name"], "nas.example.ts.net")
        self.assertEqual(parsed["version"], "1.74.0")

    def test_running_v6_only_has_no_address(self):
        parsed = parse_localapi_status(RUNNING_V6_ONLY)
        self.assertEqual(parsed["backend_state"], "Running")
        self.assertIsNone(parsed["address"])

    def test_needs_login(self):
        parsed = parse_localapi_status(NEEDS_LOGIN)
        self.assertEqual(parsed["backend_state"], "NeedsLogin")
        self.assertIsNone(parsed["address"])

    def test_missing_fields(self):
        parsed = parse_localapi_status({})
        self.assertEqual(parsed, {"backend_state": None,
                                  "address": None,
                                  "dns_name": None,
                                  "version": None})

    def test_garbage_payloads(self):
        for payload in (None, "Running", ["100.82.146.46"], 42):
            parsed = parse_localapi_status(payload)
            self.assertIsNone(parsed["backend_state"])
            self.assertIsNone(parsed["address"])

    def test_garbage_ip_entries_are_skipped(self):
        parsed = parse_localapi_status({
            "BackendState": "Running",
            "TailscaleIPs": [123, "not-an-ip", "192.168.1.1",
                             "100.64.0.7"],
        })
        # Non-CGNAT and malformed entries skipped; first valid
        # Tailscale IPv4 wins.
        self.assertEqual(parsed["address"], "100.64.0.7")

    def test_non_dict_self_and_non_string_fields(self):
        parsed = parse_localapi_status({
            "BackendState": 7,
            "Version": None,
            "Self": "nas",
        })
        self.assertIsNone(parsed["backend_state"])
        self.assertIsNone(parsed["dns_name"])
        self.assertIsNone(parsed["version"])


class TailscaleMode(unittest.TestCase):
    def test_interface_wins(self):
        self.assertEqual(tailscale_mode("100.64.0.5", None),
                         "interface")
        self.assertEqual(
            tailscale_mode("100.64.0.5",
                           parse_localapi_status(RUNNING_V4_V6)),
            "interface")

    def test_userspace_when_running_with_v4(self):
        self.assertEqual(
            tailscale_mode(None, parse_localapi_status(RUNNING_V4_V6)),
            "userspace")

    def test_down_when_not_running(self):
        self.assertEqual(
            tailscale_mode(None, parse_localapi_status(NEEDS_LOGIN)),
            "down")

    def test_down_when_running_without_v4(self):
        self.assertEqual(
            tailscale_mode(None, parse_localapi_status(RUNNING_V6_ONLY)),
            "down")

    def test_down_when_localapi_empty(self):
        self.assertEqual(tailscale_mode(None, parse_localapi_status({})),
                         "down")

    def test_unknown_when_localapi_unavailable(self):
        self.assertEqual(tailscale_mode(None, None), "unknown")


class FakeStack:
    def __init__(self):
        self.proxy_listening = False
        self.control_listening = False
        self.shutdown = threading.Event()


class InfoShapes(unittest.TestCase):
    """ListenerManager.info() with injected LocalAPI state."""

    def make_manager(self, localapi):
        mgr = ListenerManager(FakeStack())
        mgr.localapi = localapi
        return mgr

    def test_userspace_info(self):
        mgr = self.make_manager(parse_localapi_status(RUNNING_V4_V6))
        info = mgr.info()
        self.assertEqual(info["mode"], "userspace")
        self.assertEqual(info["address"], "100.82.146.46")
        self.assertIsNone(info["interface"])
        # Literally false: nothing is bound to that address.
        self.assertFalse(info["cdp_bound"])
        self.assertFalse(info["control_bound"])
        self.assertTrue(info["via_loopback"])
        self.assertEqual(info["localapi_backend_state"], "Running")

    def test_unknown_info(self):
        mgr = self.make_manager(None)
        info = mgr.info()
        self.assertEqual(info["mode"], "unknown")
        self.assertIsNone(info["address"])
        self.assertIsNone(info["localapi_backend_state"])
        self.assertNotIn("via_loopback", info)

    def test_fetch_missing_socket_returns_none(self):
        # The fallback contract: an absent socket is "LocalAPI
        # unavailable" (None), never an exception.
        self.assertIsNone(controller.fetch_localapi_status(
            "/nonexistent/tailscaled.sock", timeout=0.5))


if __name__ == "__main__":
    unittest.main()
