#!/usr/bin/env python3
"""Unit tests for the controller's tailscale listener management.

The pure selection/transition functions are tested directly, and
ListenerManager.rescan() is tested with injected interface lists
(enumerate_interface_addresses monkeypatched) and stubbed
start/stop, so the bind / rebind / unbind decisions are verified
without needing a real tailscale interface.

Run: python3 -m unittest discover -s tests -v
Standard library only.
"""

import os
import sys
import threading
import unittest
from unittest import mock

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, REPO_ROOT)

import controller  # noqa: E402
from controller import ListenerManager, bind_transition, choose_tailnet  # noqa: E402


class ChooseTailnet(unittest.TestCase):
    def test_returns_interface_and_address(self):
        candidates = [("eth0", "192.168.1.50"),
                      ("tailscale0", "100.82.146.46"),
                      ("lo", "127.0.0.1")]
        self.assertEqual(choose_tailnet(candidates),
                         ("tailscale0", "100.82.146.46"))

    def test_none_when_absent(self):
        self.assertEqual(choose_tailnet([("eth0", "192.168.1.50")]),
                         (None, None))
        self.assertEqual(choose_tailnet([]), (None, None))


class BindTransition(unittest.TestCase):
    def test_matrix(self):
        self.assertEqual(bind_transition(None, None), "keep")
        self.assertEqual(bind_transition("100.64.0.1", "100.64.0.1"), "keep")
        self.assertEqual(bind_transition(None, "100.64.0.1"), "bind")
        self.assertEqual(bind_transition("100.64.0.1", None), "unbind")
        self.assertEqual(bind_transition("100.64.0.1", "100.64.0.2"),
                         "rebind")


class FakeStack:
    def __init__(self):
        self.proxy_listening = False
        self.control_listening = False
        self.shutdown = threading.Event()


class RescanDecisions(unittest.TestCase):
    """Drive rescan() through appear -> change -> disappear with a
    recording stand-in for real socket binds."""

    def make_manager(self):
        mgr = ListenerManager(FakeStack())
        self.calls = []

        def fake_start(service, addr):
            self.calls.append(("start", service, addr))
            record = {"service": service, "addr": addr, "listening": True}
            with mgr.lock:
                mgr.listeners[(service, addr)] = record
            return record

        def fake_stop(service, addr):
            self.calls.append(("stop", service, addr))
            with mgr.lock:
                mgr.listeners.pop((service, addr), None)

        mgr._start = fake_start
        mgr._stop = fake_stop
        return mgr

    def scan(self, mgr, candidates):
        with mock.patch.object(controller, "enumerate_interface_addresses",
                               return_value=candidates):
            mgr.rescan(force=True)

    def test_appear_change_disappear(self):
        mgr = self.make_manager()

        # No tailscale address: nothing binds, info is null.
        self.scan(mgr, [("eth0", "192.168.1.50"), ("lo", "127.0.0.1")])
        self.assertEqual(self.calls, [])
        info = mgr.info()
        self.assertIsNone(info["address"])
        self.assertFalse(info["cdp_bound"])

        # Address appears: both services bind it.
        self.scan(mgr, [("tailscale0", "100.64.0.5"),
                        ("eth0", "192.168.1.50")])
        self.assertEqual(self.calls,
                         [("start", "cdp", "100.64.0.5"),
                          ("start", "control", "100.64.0.5")])
        info = mgr.info()
        self.assertEqual(info["interface"], "tailscale0")
        self.assertEqual(info["address"], "100.64.0.5")
        self.assertTrue(info["cdp_bound"])
        self.assertTrue(info["control_bound"])

        # Same address again: keep, no calls.
        self.calls.clear()
        self.scan(mgr, [("tailscale0", "100.64.0.5")])
        self.assertEqual(self.calls, [])

        # Address changes: stop old, start new, per service.
        self.scan(mgr, [("tailscale0", "100.64.0.9")])
        self.assertEqual(self.calls,
                         [("stop", "cdp", "100.64.0.5"),
                          ("start", "cdp", "100.64.0.9"),
                          ("stop", "control", "100.64.0.5"),
                          ("start", "control", "100.64.0.9")])
        self.assertEqual(mgr.info()["address"], "100.64.0.9")

        # Address disappears: both unbind, info back to null.
        self.calls.clear()
        self.scan(mgr, [("eth0", "192.168.1.50")])
        self.assertEqual(self.calls,
                         [("stop", "cdp", "100.64.0.9"),
                          ("stop", "control", "100.64.0.9")])
        info = mgr.info()
        self.assertIsNone(info["address"])
        self.assertIsNone(info["interface"])
        self.assertFalse(info["cdp_bound"])
        self.assertFalse(info["control_bound"])


if __name__ == "__main__":
    unittest.main()
