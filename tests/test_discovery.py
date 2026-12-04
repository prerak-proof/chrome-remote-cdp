#!/usr/bin/env python3
"""Unit tests for discover_tailnet_ip.py (the .env setup helper).

Run: python3 -m unittest discover -s tests -v
Standard library only.
"""

import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, REPO_ROOT)

from discover_tailnet_ip import choose_tailnet_address, parse_fib_trie  # noqa: E402


class ChooseTailnetAddress(unittest.TestCase):
    def test_picks_tailnet_over_lan_and_docker(self):
        candidates = [
            ("eth0", "192.168.1.50"),
            ("docker0", "172.17.0.1"),
            ("tailscale0", "100.82.146.46"),
            ("lo", "127.0.0.1"),
        ]
        self.assertEqual(choose_tailnet_address(candidates), "100.82.146.46")

    def test_picks_100x_on_non_tailscale_interface_name(self):
        candidates = [("eth0", "192.168.1.50"), ("tun0", "100.64.1.2")]
        self.assertEqual(choose_tailnet_address(candidates), "100.64.1.2")

    def test_returns_none_when_absent(self):
        candidates = [("eth0", "192.168.1.50"), ("lo", "127.0.0.1"),
                      ("docker0", "172.17.0.1")]
        self.assertIsNone(choose_tailnet_address(candidates))

    def test_returns_none_for_empty(self):
        self.assertIsNone(choose_tailnet_address([]))

    def test_cgnat_boundaries(self):
        # 100.64.0.0/10 = 100.64.0.0 .. 100.127.255.255
        self.assertEqual(choose_tailnet_address([("t", "100.127.255.255")]),
                         "100.127.255.255")
        self.assertIsNone(choose_tailnet_address([("t", "100.128.0.1")]))
        self.assertIsNone(choose_tailnet_address([("t", "100.63.255.255")]))

    def test_prefers_tailscale_named_interface(self):
        candidates = [("tun9", "100.64.0.9"), ("tailscale0", "100.64.0.5")]
        self.assertEqual(choose_tailnet_address(candidates), "100.64.0.5")

    def test_address_change_is_reflected(self):
        before = [("tailscale0", "100.82.146.46")]
        after = [("tailscale0", "100.101.3.7")]
        self.assertEqual(choose_tailnet_address(before), "100.82.146.46")
        self.assertEqual(choose_tailnet_address(after), "100.101.3.7")

    def test_ignores_garbage_addresses(self):
        candidates = [("eth0", "not-an-ip"), ("tailscale0", "100.64.0.3")]
        self.assertEqual(choose_tailnet_address(candidates), "100.64.0.3")


FIB_TRIE_SNIPPET = """Main:
  +-- 0.0.0.0/0 2 0 2
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     +-- 100.64.0.0/10 1 0 1
        |-- 100.82.146.46
           /32 host LOCAL
"""


class ParseFibTrie(unittest.TestCase):
    def test_extracts_only_local_addresses(self):
        found = parse_fib_trie(FIB_TRIE_SNIPPET)
        addrs = [a for _, a in found]
        self.assertIn("127.0.0.1", addrs)
        self.assertIn("100.82.146.46", addrs)
        self.assertNotIn("127.255.255.255", addrs)  # BROADCAST, not LOCAL

    def test_selection_over_fib_trie_output(self):
        found = parse_fib_trie(FIB_TRIE_SNIPPET)
        self.assertEqual(choose_tailnet_address(found), "100.82.146.46")


class ScriptBehaviour(unittest.TestCase):
    def test_script_exits_nonzero_without_tailnet_address(self):
        # The test host for this suite normally has no 100.x address;
        # if it ever does, this test would need the fixture path
        # instead. Skip rather than fail spuriously in that case.
        proc = subprocess.run(
            [sys.executable,
             os.path.join(REPO_ROOT, "discover_tailnet_ip.py")],
            capture_output=True, text=True, timeout=30)
        if proc.returncode == 0 and proc.stdout.strip().startswith("100."):
            self.skipTest("test host unexpectedly has a tailnet address")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("100.64.0.0/10", proc.stderr)


if __name__ == "__main__":
    unittest.main()
