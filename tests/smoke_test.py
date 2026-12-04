#!/usr/bin/env python3
"""Smoke test for a running nas-chrome container.

Exercises the control API and the CDP proxy end to end:

  1. GET  <control>/health        -- layers reported, infra up
  2. POST <control>/park          -- Chromium parks
  3. GET  <cdp>/json/version      -- a CDP knock wakes Chromium
  4. POST <control>/park          -- park again
  5. POST <control>/launch        -- control-port launch wakes it
  6. POST <control>/restart       -- only with --include-restart:
     the controller exits and (under Docker's restart policy) the
     stack comes back; the test waits for /health again

Usage:
  python3 tests/smoke_test.py \
      [--control-url http://127.0.0.1:19224] \
      [--cdp-url http://127.0.0.1:19222] [--timeout 120] \
      [--include-restart]

On the deployed NAS the CDP/control listeners bind the host's
Tailscale address and host loopback (host networking; see
README.md). The loopback defaults below therefore work on the NAS
itself and in local test harnesses that run the controller
directly; from another tailnet device, pass the NAS's Tailscale
address explicitly, e.g. --control-url http://100.x.x.x:19224
--cdp-url http://100.x.x.x:19222 (read the current address from
/health's `tailscale` block, via loopback on the NAS).

If the environment variable FAKE_LOCALAPI is set, the harness is
running a fake tailscaled LocalAPI in the DSM userspace shape and
the smoke test additionally expects mode "userspace" in /health.
Python 3 standard library only. Exit code 0 = all checks passed.
"""

import argparse
import json
import os
import sys
import time
import urllib.request

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)
    return ok


def request(method, url, timeout=30):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode())


def wait_chromium_state(control_url, want, timeout):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, health = request("GET", control_url + "/health")
        last = health["chromium"]["state"]
        if last == want:
            return health
        time.sleep(1)
    raise TimeoutError(f"chromium did not reach state {want!r} "
                       f"(last={last!r}) within {timeout}s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--control-url", default="http://127.0.0.1:19224")
    ap.add_argument("--cdp-url", default="http://127.0.0.1:19222")
    ap.add_argument("--timeout", type=int, default=120,
                    help="per-wait timeout in seconds")
    ap.add_argument("--include-restart", action="store_true",
                    help="also exercise POST /restart at the end "
                         "(needs Docker's restart policy to bring "
                         "the container back)")
    args = ap.parse_args()
    control = args.control_url.rstrip("/")
    cdp = args.cdp_url.rstrip("/")

    # 1. Health: controller and infrastructure layers.
    try:
        _, health = request("GET", control + "/health")
    except Exception as exc:
        check("GET /health responds", False, repr(exc))
        return 1
    check("GET /health responds", True,
          f"status={health.get('status')}")
    check("controller reports pid/uptime",
          bool(health["controller"]["pid"])
          and health["controller"]["uptime_seconds"] >= 0)
    check("xvfb running", health["xvfb"]["running"] is True)
    check("vnc port accepting", health["vnc"]["port_accepting"] is True)
    check("novnc port accepting", health["novnc"]["port_accepting"] is True)
    check("cdp proxy listening", health["cdp_proxy"]["listening"] is True)
    check("health reports code source",
          health.get("code_source") in ("baked", "live"),
          f"code_source={health.get('code_source')} "
          f"ref={health.get('code_ref')} sha={health.get('code_sha')}")
    ts = health.get("tailscale", {})
    check("health reports tailscale bind state",
          "tailscale" in health
          and "cdp_bound" in ts and "control_bound" in ts
          and ts.get("mode") in ("interface", "userspace", "down",
                                 "unknown")
          and "localapi_backend_state" in ts,
          f"mode={ts.get('mode')} interface={ts.get('interface')} "
          f"address={ts.get('address')} "
          f"cdp_bound={ts.get('cdp_bound')} "
          f"control_bound={ts.get('control_bound')} "
          f"localapi_backend_state={ts.get('localapi_backend_state')}")
    if ts.get("mode") == "interface":
        check("tailscale listeners bound in interface mode",
              ts.get("cdp_bound") is True
              and ts.get("control_bound") is True)
    if ts.get("mode") == "userspace":
        check("userspace mode reports via_loopback and the address",
              ts.get("via_loopback") is True
              and bool(ts.get("address"))
              and ts.get("localapi_backend_state") == "Running")
    if os.environ.get("FAKE_LOCALAPI"):
        # The harness runs a fake tailscaled LocalAPI in userspace
        # shape; the controller must see exactly that.
        check("FAKE_LOCALAPI: mode is userspace",
              ts.get("mode") == "userspace",
              f"mode={ts.get('mode')}")

    # 2. Park via the control port.
    try:
        request("POST", control + "/park")
        health = wait_chromium_state(control, "parked", args.timeout)
        check("POST /park parks Chromium", True)
        # Status reads "parked" only when the tailscale side is
        # healthy for the host's shape: bound to the address in
        # interface mode, or loopback-delivered in userspace mode.
        # In down/unknown mode the correct overall status is
        # "degraded" (CDP is unreachable from the tailnet) even
        # though Chromium is parked.
        if health.get("tailscale", {}).get("mode") in ("interface",
                                                       "userspace"):
            check("health status is 'parked' after park",
                  health["status"] == "parked",
                  f"status={health['status']}")
        else:
            check("health status is 'degraded' after park "
                  "(tailscale mode "
                  f"{health.get('tailscale', {}).get('mode')})",
                  health["status"] == "degraded",
                  f"status={health['status']}")
    except Exception as exc:
        check("POST /park parks Chromium", False, repr(exc))

    # 3. A CDP knock wakes Chromium and answers /json/version.
    try:
        _, version = request("GET", cdp + "/json/version",
                             timeout=args.timeout)
        check("CDP /json/version through proxy (wake on knock)",
              bool(version.get("Browser")), f"Browser={version.get('Browser')}")
        wait_chromium_state(control, "running", args.timeout)
        check("chromium state is running after CDP knock", True)
    except Exception as exc:
        check("CDP /json/version through proxy (wake on knock)", False,
              repr(exc))

    # 4+5. Park again, then launch via the control port.
    try:
        request("POST", control + "/park")
        wait_chromium_state(control, "parked", args.timeout)
        _, health = request("POST", control + "/launch",
                            timeout=args.timeout + 30)
        check("POST /launch wakes Chromium",
              health["chromium"]["state"] in ("running", "starting"),
              f"state={health['chromium']['state']}")
        health = wait_chromium_state(control, "running", args.timeout)
        check("chromium backend accepting after /launch",
              health["cdp_backend"]["accepting"] is True)
    except Exception as exc:
        check("POST /launch wakes Chromium", False, repr(exc))

    # 6. Optional: /restart exits the controller; the stack must
    # come back under the restart policy (uptime resets).
    if args.include_restart:
        try:
            before = request("GET", control + "/health")[1]
            _, payload = request("POST", control + "/restart")
            check("POST /restart acknowledges", payload.get("restarting") is True)
            deadline = time.time() + args.timeout
            back = None
            while time.time() < deadline:
                time.sleep(2)
                try:
                    candidate = request("GET", control + "/health",
                                        timeout=5)[1]
                except Exception:
                    continue
                if candidate["controller"]["uptime_seconds"] \
                        < before["controller"]["uptime_seconds"]:
                    back = candidate
                    break
            check("stack returns after /restart (restart policy)",
                  back is not None)
        except Exception as exc:
            check("POST /restart cycle", False, repr(exc))

    print()
    if FAILURES:
        print(f"SMOKE TEST FAILED: {len(FAILURES)} check(s): {FAILURES}")
        return 1
    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
