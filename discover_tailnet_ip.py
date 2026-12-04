#!/usr/bin/env python3
"""Discover this host's Tailscale IPv4 address. Host diagnostic.

Prints the host's IPv4 address in Tailscale's CGNAT range
(100.64.0.0/10) on stdout and exits 0. When no such address exists,
prints a clear error to stderr and exits 1.

Nobody needs to run this for the stack to work: under host
networking the controller performs this same selection in-process
(same rules: interfaces named tailscale* preferred, else any
100.64.0.0/10 address) and binds the CDP/control listeners to the
address it finds. This script is the operator's window onto that
logic -- run it on the NAS to see what the controller should
discover, e.g. when /health's `tailscale` block disagrees with
expectations. No address is hardcoded anywhere, and none is
configured anywhere either.

Enumeration: socket.if_nameindex + SIOCGIFADDR ioctl (standard
library only). If ioctl enumeration yields no addresses at all,
fall back to parsing /proc/net/fib_trie for local addresses.

The selection function is pure and unit-tested
(tests/test_discovery.py).
"""

import fcntl
import ipaddress
import re
import socket
import struct
import sys

TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")
SIOCGIFADDR = 0x8915


def choose_tailnet_address(candidates):
    """Pure function: candidates is a list of (interface, address)
    pairs; return the chosen Tailscale CGNAT (100.64.0.0/10)
    address, or None. Interfaces named tailscale* win; ties break
    by interface name so the choice is deterministic."""
    matches = []
    for iface, addr in candidates:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip in TAILNET_NET:
            matches.append((iface, str(ip)))
    if not matches:
        return None
    matches.sort(key=lambda m: (0 if m[0].startswith("tailscale") else 1,
                                m[0], m[1]))
    return matches[0][1]


def parse_fib_trie(text):
    """Pure function: extract local IPv4 addresses from the text of
    /proc/net/fib_trie (the '/32 host LOCAL' entries). Interface
    names are not available there, so addresses come back paired
    with the placeholder interface name 'fib_trie'."""
    addrs = []
    current = None
    for line in text.splitlines():
        m = re.search(r"\|--\s+(\d+\.\d+\.\d+\.\d+)", line)
        if m:
            current = m.group(1)
            continue
        if current and "/32 host LOCAL" in line:
            addrs.append(("fib_trie", current))
            current = None
    return addrs


def enumerate_interface_addresses():
    """[(interface, IPv4 address)] via if_nameindex + ioctl, with a
    /proc/net/fib_trie fallback when ioctl enumeration finds
    nothing at all."""
    results = []
    try:
        ifaces = socket.if_nameindex()
    except OSError:
        ifaces = []
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for _, name in ifaces:
            try:
                ifreq = fcntl.ioctl(
                    sock.fileno(), SIOCGIFADDR,
                    struct.pack("256s", name.encode()[:15]))
                results.append((name, socket.inet_ntoa(ifreq[20:24])))
            except OSError:
                continue  # interface has no IPv4 address
    except OSError:
        results = []
    finally:
        if sock is not None:
            sock.close()
    if not results:
        try:
            with open("/proc/net/fib_trie") as fh:
                results = parse_fib_trie(fh.read())
        except OSError:
            pass
    return results


def main():
    candidates = enumerate_interface_addresses()
    chosen = choose_tailnet_address(candidates)
    if chosen is None:
        seen = ", ".join(f"{i}={a}" for i, a in candidates) or "none"
        print("discover_tailnet_ip: no IPv4 address in Tailscale range "
              f"100.64.0.0/10 found on this host (interfaces seen: "
              f"{seen}). Is Tailscale up?", file=sys.stderr)
        return 1
    print(chosen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
