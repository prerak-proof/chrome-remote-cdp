#!/usr/bin/env python3
"""Controller for the nas-chrome container. Runs as PID 1.

Single owner of the whole stack lifecycle:

  - Xvfb (virtual display :99), openbox, x11vnc, websockify/noVNC are
    infrastructure children: started in order, supervised, restarted
    with backoff if they die.
  - Chromium is the workload child: started on boot, parked after
    IDLE_SECONDS with no CDP/VNC activity, woken on demand. Its real
    CDP port (9223) is container-internal.
  - The CDP proxy (container port 9222) is integrated into this
    process: a connection wakes Chromium, waits for the backend,
    then pipes bytes both ways. There is no separate proxy process
    to die silently -- if this process dies, the container dies and
    Docker's restart policy is the watchdog.
  - The control server (container port 9224) reports per-layer health and can
    launch/park Chromium, so a failure is diagnosable in one call:
    GET /health, POST /launch, POST /park. POST /restart and
    POST /refresh_code respond, then exit this process on purpose so
    Docker restarts the container (refresh_code additionally leaves
    a marker telling the bootstrap to fetch fresh code first).

Networking: the container joins the external ai-bridge Docker
network (the house pattern for NAS stacks). Inside the container
everything binds 0.0.0.0 as in the old stack -- CDP proxy 9222,
control 9224, websockify 6080, x11vnc 5900, Chromium backend 9223.
The security gate is on the HOST side: compose publishes the CDP
and control ports bound only to the NAS's tailnet address, which
deploy.sh discovers on the box at deploy time and writes into the
stack .env (TAILNET_IP) -- no hardcoded address anywhere. The
controller cannot see the host-side publish from inside a bridge
network; /health reports the container's own interfaces factually
(tailnet_bind) and claims nothing about the host bind.

Lock recovery is part of the lifecycle, by design:
  - Before every Xvfb start (with no Xvfb running), stale
    /tmp/.X99-lock and /tmp/.X11-unix/X99 are removed.
  - Before every Chromium launch (with Chromium not running), a
    leftover profile SingletonLock whose PID is not a live Chromium
    in this container is removed along with SingletonCookie and
    SingletonSocket, so Chromium never shows the "profile is in use"
    unlock dialog after a hard kill or recreate.

Python 3 standard library only (the NAS CPU has no AVX; nothing here
needs a native dependency anyway).
"""

import fcntl
import http.client
import http.server
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------- config

def env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"controller: ignoring invalid {name}={raw!r}, using {default}",
              flush=True)
        return default


PROFILE_DIR = os.environ.get("PROFILE_DIR", "/config/profile")
IDLE_SECONDS = env_int("IDLE_SECONDS", 900)
DISPLAY_NUM = env_int("DISPLAY_NUM", 99)
# Container-internal ports (bridge network; the host-side published
# ports are 19222/19224/6082 -- see docker-compose.yaml).
CDP_PROXY_PORT = env_int("CDP_PROXY_PORT", 9222)
CDP_BACKEND_PORT = env_int("CDP_BACKEND_PORT", 9223)
CONTROL_PORT = env_int("CONTROL_PORT", 9224)
VNC_PORT = env_int("VNC_PORT", 5900)
NOVNC_PORT = env_int("NOVNC_PORT", 6080)
CHROMIUM_BIN = os.environ.get("CHROMIUM_BIN", "chromium")
CHROMIUM_LOG = os.environ.get("CHROMIUM_LOG", "/tmp/chromium.log")
BACKEND_WAIT_SECONDS = env_int("BACKEND_WAIT_SECONDS", 120)
VNC_PASSWORD = os.environ.get("VNC_PASSWORD", "")
LIVE_DIR = os.environ.get("APP_LIVE_DIR", "/app-live")
REFRESH_MARKER = os.path.join(LIVE_DIR, "refresh-requested")
CODE_INFO_PATH = os.path.join(LIVE_DIR, "code-info.json")

DISPLAY = f":{DISPLAY_NUM}"
X_LOCK = f"/tmp/.X{DISPLAY_NUM}-lock"
X_SOCKET = f"/tmp/.X11-unix/X{DISPLAY_NUM}"

STARTED_AT = time.time()
STARTED_AT_ISO = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(STARTED_AT))


def parse_allowlist(raw):
    nets = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            print(f"controller: ignoring invalid CDP_ALLOW_CIDRS entry {part!r}",
                  flush=True)
    return nets


ALLOW_NETS = parse_allowlist(os.environ.get("CDP_ALLOW_CIDRS", ""))


def log(msg):
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{ts} controller: {msg}", flush=True)


def ip_allowed(ip_str):
    """CDP/control source allowlist. EXPERIMENTAL -- see README.

    Empty list = allow all. Loopback is always allowed (the compose
    healthcheck depends on it). Known limitation, documented in the
    README SECURITY section: under Docker published-port NAT the
    source IP seen in-container is typically the bridge gateway, not
    the real client, so this list is NOT reliable as a gate in this
    deployment shape. The specific-IP host publish (TAILNET_IP) is
    the real gate; this is kept only as an optional extra signal.
    """
    if not ALLOW_NETS:
        return True
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    return any(ip in net for net in ALLOW_NETS)


# ------------------------------------------------- interface reporting
# The authoritative tailnet discovery happens at deploy time, on the
# host, in discover_tailnet_ip.py (driven by deploy.sh). The copies
# below exist only so /health can report the container's own
# interfaces factually; on a bridge network the host's tailnet
# address is normally NOT visible in-container, and the controller
# does not pretend otherwise.

TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")
SIOCGIFADDR = 0x8915


def choose_tailnet_address(candidates):
    """Pure function: candidates is a list of (interface, address)
    pairs; return the chosen Tailscale CGNAT (100.64.0.0/10) address,
    or None. Interfaces named tailscale* win; ties break by interface
    name so the choice is deterministic."""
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


def enumerate_interface_addresses():
    """[(interface, IPv4 address)] for every interface, via
    socket.if_nameindex + SIOCGIFADDR ioctl. Standard library only."""
    results = []
    try:
        ifaces = socket.if_nameindex()
    except OSError:
        return results
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in ifaces:
            try:
                ifreq = fcntl.ioctl(
                    sock.fileno(), SIOCGIFADDR,
                    struct.pack("256s", name.encode()[:15]))
                addr = socket.inet_ntoa(ifreq[20:24])
                results.append((name, addr))
            except OSError:
                continue  # interface has no IPv4 address
    finally:
        sock.close()
    return results


# ---------------------------------------------------------------- helpers

def pid_alive(pid):
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def proc_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def tcp_accepting(port, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def established_local_or_remote_ports():
    """Set of TCP ports (local or remote) with an ESTABLISHED socket,
    parsed from /proc/net/tcp{,6}. State 01 = ESTABLISHED."""
    ports = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as fh:
                lines = fh.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4 or parts[3] != "01":
                continue
            for addr in (parts[1], parts[2]):
                try:
                    ports.add(int(addr.rsplit(":", 1)[1], 16))
                except (ValueError, IndexError):
                    pass
    return ports


def tail_lines(path, count):
    try:
        with open(path, errors="replace") as fh:
            lines = fh.read().splitlines()
        return lines[-count:]
    except OSError:
        return []


# ---------------------------------------------------------------- children

class Child:
    """One supervised subprocess."""

    def __init__(self, name, argv, env_extra=None, log_path=None):
        self.name = name
        self.argv = argv
        self.env_extra = env_extra or {}
        self.log_path = log_path
        self.proc = None
        self.started_at = None
        self.restarts = 0
        self.next_restart_at = 0.0
        self.backoff = 1.0
        self.exit_noted = False

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def pid(self):
        return self.proc.pid if self.proc is not None else None

    def start(self):
        env = dict(os.environ)
        env.update(self.env_extra)
        out = subprocess.DEVNULL
        err = subprocess.STDOUT
        log_fh = None
        if self.log_path:
            log_fh = open(self.log_path, "ab", buffering=0)
            out = log_fh
        try:
            self.proc = subprocess.Popen(
                self.argv, env=env, stdout=out, stderr=err,
                start_new_session=True,
            )
        finally:
            if log_fh is not None:
                log_fh.close()
        self.started_at = time.time()
        self.exit_noted = False
        log(f"started {self.name} pid={self.proc.pid}: {' '.join(self.argv)}")

    def stop(self, timeout=5.0):
        if not self.alive():
            return
        pid = self.proc.pid
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                self.proc.terminate()
            except OSError:
                pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.alive():
                return
            time.sleep(0.1)
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                self.proc.kill()
            except OSError:
                pass


# Exit statuses collected by the SIGCHLD reaper (pid -> exit code).
_reaped = {}
_reaped_lock = threading.Lock()


def _sigchld_handler(signum, frame):
    # Reap everything that has exited; record statuses so Child.alive()
    # checks via Popen.poll() stay consistent (we set returncode on the
    # matching Popen objects in the supervisor, from _reaped).
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        except InterruptedError:
            continue
        if pid <= 0:
            return
        code = os.waitstatus_to_exitcode(status)
        with _reaped_lock:
            _reaped[pid] = code


def sync_reaped(children):
    """Fold reaped statuses into Popen objects so poll() does not try
    to waitpid a second time."""
    with _reaped_lock:
        items = list(_reaped.items())
    for child in children:
        proc = child.proc
        if proc is not None and proc.returncode is None:
            for pid, code in items:
                if pid == proc.pid:
                    proc.returncode = code


# ---------------------------------------------------------------- stack

class Stack:
    def __init__(self):
        # RLock: supervisor paths call start/park while already holding it.
        self.lock = threading.RLock()
        self.shutdown = threading.Event()

        self.xvfb = Child("xvfb", ["Xvfb", DISPLAY, "-screen", "0",
                                   "1600x1000x24", "-nolisten", "tcp"])
        self.openbox = Child("openbox", ["openbox"], env_extra={"DISPLAY": DISPLAY})
        self.x11vnc = None  # built after the password file exists
        self.novnc = Child("novnc", ["websockify", "--web", "/usr/share/novnc",
                                     str(NOVNC_PORT), f"localhost:{VNC_PORT}"])
        self.infra = []  # filled by start_infra()

        # Chromium state machine: parked | starting | running | failed
        self.chromium = Child("chromium", [], env_extra={"DISPLAY": DISPLAY})
        self.chromium_state = "parked"
        self.chromium_desired = False
        self.chromium_started_at = None
        self.chromium_next_retry_at = 0.0
        self.chromium_backoff = 5.0
        self.chromium_failure = None  # dict when state == failed
        self.last_activity = time.time()

        self.proxy_sessions = 0
        self.proxy_listening = False
        self.control_listening = False

        # Profile lock bookkeeping for /health.
        self.profile_lock_status = "none"
        self.last_lock_recovery = None

    # ---------------------------------------------------------- X locks

    def clear_stale_x_lock(self):
        if self.xvfb.alive():
            return
        for path in (X_LOCK, X_SOCKET):
            try:
                if os.path.lexists(path):
                    os.unlink(path)
                    log(f"removed stale X lock {path}")
            except OSError as exc:
                log(f"could not remove stale X lock {path}: {exc}")

    # ------------------------------------------------- profile lock recovery

    def recover_profile_lock(self):
        """Clear a leftover Chromium SingletonLock when Chromium is not
        running and the lock's PID is not a live Chromium here."""
        if self.chromium.alive():
            self.profile_lock_status = "held-by-running-chromium"
            return
        lock_path = os.path.join(PROFILE_DIR, "SingletonLock")
        if not os.path.lexists(lock_path):
            self.profile_lock_status = (
                "stale-cleared" if self.last_lock_recovery else "none")
            return
        target = ""
        try:
            target = os.readlink(lock_path)
        except OSError:
            target = ""
        pid = None
        match = re.search(r"-(\d+)$", target or "")
        if match:
            pid = int(match.group(1))
        reason = None
        if pid is None:
            reason = f"unparseable SingletonLock target {target!r}"
        elif not pid_alive(pid):
            reason = f"SingletonLock PID {pid} is not alive"
        elif "chromium" not in proc_cmdline(pid).lower() \
                and "chrome" not in proc_cmdline(pid).lower():
            reason = f"SingletonLock PID {pid} is alive but is not Chromium"
        if reason is None:
            # A live Chromium we do not own holds the profile. Do not
            # touch the lock; the launch will surface the failure.
            self.profile_lock_status = "held-by-running-chromium"
            log(f"profile lock held by live pid {pid} ({target!r}); leaving it")
            return
        removed = []
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            path = os.path.join(PROFILE_DIR, name)
            try:
                if os.path.islink(path) or os.path.isfile(path):
                    os.unlink(path)
                    removed.append(name)
                elif os.path.isdir(path):
                    shutil.rmtree(path)
                    removed.append(name)
            except OSError as exc:
                log(f"could not remove {path}: {exc}")
        self.last_lock_recovery = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "lock_target": target,
            "lock_pid": pid,
            "reason": reason,
            "removed": removed,
        }
        self.profile_lock_status = "stale-cleared"
        log(f"recovered stale profile lock: {reason}; removed {removed}")

    # ---------------------------------------------------------- infra

    def build_x11vnc(self):
        argv = ["x11vnc", "-display", DISPLAY, "-forever", "-shared",
                "-rfbport", str(VNC_PORT)]
        if VNC_PASSWORD:
            passfile = "/tmp/vncpass"
            try:
                subprocess.run(["x11vnc", "-storepasswd", VNC_PASSWORD, passfile],
                               check=True, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                argv += ["-rfbauth", passfile]
            except (subprocess.CalledProcessError, OSError) as exc:
                log(f"WARNING: could not store VNC password ({exc}); "
                    "starting x11vnc without a password")
                argv += ["-nopw"]
        else:
            log("WARNING: VNC_PASSWORD is not set; x11vnc runs with -nopw")
            argv += ["-nopw"]
        return Child("x11vnc", argv)

    def start_infra(self):
        self.clear_stale_x_lock()
        self.xvfb.start()
        # Wait for the display socket so dependents don't race Xvfb.
        deadline = time.time() + 10
        while time.time() < deadline:
            if os.path.exists(X_SOCKET) or not self.xvfb.alive():
                break
            time.sleep(0.1)
        if not self.xvfb.alive():
            log("Xvfb exited during startup; supervisor will retry")
        self.openbox.start()
        if self.x11vnc is None:
            self.x11vnc = self.build_x11vnc()
        self.x11vnc.start()
        self.novnc.start()
        self.infra = [self.xvfb, self.openbox, self.x11vnc, self.novnc]

    def supervise_infra(self):
        now = time.time()
        for child in self.infra:
            if child.alive():
                if child.backoff_reset_due(now):
                    child.backoff = 1.0
                continue
            if child.proc is None:
                continue  # not started yet; start_infra handles first start
            if not child.exit_noted:
                child.exit_noted = True
                rc = child.proc.poll()
                log(f"{child.name} exited (rc={rc}); restarting in "
                    f"{child.backoff:.0f}s backoff")
                child.next_restart_at = now + child.backoff
                child.backoff = min(child.backoff * 2, 30.0)
                child.restarts += 1
                continue
            if now >= child.next_restart_at:
                if child.name == "xvfb":
                    self.clear_stale_x_lock()
                try:
                    child.start()
                except OSError as exc:
                    log(f"could not restart {child.name}: {exc}")
                    child.next_restart_at = now + child.backoff
                    child.exit_noted = True

    # ---------------------------------------------------------- chromium

    def chromium_argv(self):
        return [
            CHROMIUM_BIN,
            f"--remote-debugging-port={CDP_BACKEND_PORT}",
            # Container-internal only (never published); 0.0.0.0
            # within the container network, as in the old stack --
            # the proxy and Chromium are the same container, and the
            # host-side gate is the specific-IP publish in compose.
            "--remote-debugging-address=0.0.0.0",
            f"--user-data-dir={PROFILE_DIR}",
            "--no-sandbox",
            "--test-type",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--start-maximized",
            "about:blank",
        ]

    def start_chromium(self, reason):
        with self.lock:
            if self.chromium_state in ("starting", "running") \
                    and self.chromium.alive():
                self.last_activity = time.time()
                return
            if not self.xvfb.alive():
                log("chromium start requested but Xvfb is down; "
                    "infra supervisor will recover X first")
            self.recover_profile_lock()
            self.chromium.argv = self.chromium_argv()
            self.chromium.log_path = CHROMIUM_LOG
            try:
                self.chromium.start()
            except OSError as exc:
                self.chromium_state = "failed"
                self.chromium_failure = {
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "error": f"launch failed: {exc}",
                    "log_tail": tail_lines(CHROMIUM_LOG, 20),
                }
                self.chromium_next_retry_at = time.time() + self.chromium_backoff
                log(f"chromium launch failed: {exc}")
                return
            self.chromium_state = "starting"
            self.chromium_desired = True
            self.chromium_started_at = time.time()
            self.chromium_failure = None
            self.last_activity = time.time()
            log(f"chromium starting ({reason})")

    def kill_chromium_leftovers(self):
        """Kill any process still holding the backend debugging port
        after the main Chromium process is gone (renderer/zygote
        leftovers would otherwise block the next launch's port)."""
        needle = f"remote-debugging-port={CDP_BACKEND_PORT}"
        own = self.chromium.pid()
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            if pid == own or pid == os.getpid():
                continue
            if needle in proc_cmdline(pid):
                log(f"killing leftover chromium process pid={pid}")
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    def park_chromium(self, reason):
        with self.lock:
            self.chromium_desired = False
            if self.chromium.alive():
                log(f"parking chromium ({reason})")
                self.chromium.stop(timeout=5.0)
            self.kill_chromium_leftovers()
            self.chromium_state = "parked"
            self.chromium_failure = None

    def note_chromium_exit(self):
        rc = self.chromium.proc.poll() if self.chromium.proc else None
        ran_for = time.time() - (self.chromium_started_at or time.time())
        self.kill_chromium_leftovers()
        if not self.chromium_desired:
            self.chromium_state = "parked"
            return
        quick = ran_for < 10
        self.chromium_state = "failed"
        self.chromium_failure = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "error": f"chromium exited rc={rc} after {ran_for:.1f}s"
                     + (" (within 10s of launch)" if quick else ""),
            "log_tail": tail_lines(CHROMIUM_LOG, 20),
        }
        self.chromium_next_retry_at = time.time() + self.chromium_backoff
        log(f"chromium failed: {self.chromium_failure['error']}; "
            f"retry in {self.chromium_backoff:.0f}s; log tail: "
            f"{self.chromium_failure['log_tail'][-3:]}")
        self.chromium_backoff = min(self.chromium_backoff * 2, 120.0)

    def supervise_chromium(self):
        now = time.time()
        with self.lock:
            alive = self.chromium.alive()
            if self.chromium_state == "starting":
                if not alive:
                    self.note_chromium_exit()
                elif tcp_accepting(CDP_BACKEND_PORT, timeout=0.3):
                    self.chromium_state = "running"
                    self.chromium_backoff = 5.0
                    self.last_activity = now
                    log("chromium is up; CDP backend accepting connections")
                elif now - (self.chromium_started_at or now) \
                        > BACKEND_WAIT_SECONDS:
                    log("chromium did not open its CDP backend in time; "
                        "treating as failed")
                    self.chromium.stop(timeout=3.0)
                    self.note_chromium_exit()
                return
            if self.chromium_state == "running":
                if not alive:
                    self.note_chromium_exit()
                    return
                ports = established_local_or_remote_ports()
                busy = CDP_BACKEND_PORT in ports or VNC_PORT in ports \
                    or self.proxy_sessions > 0
                if busy:
                    self.last_activity = now
                elif now - self.last_activity >= IDLE_SECONDS:
                    self.park_chromium(f"idle {IDLE_SECONDS}s")
                return
            if self.chromium_state == "failed":
                if self.chromium_desired \
                        and now >= self.chromium_next_retry_at:
                    self.start_chromium("retry after failure")
                return
            if self.chromium_state == "parked":
                # Wake if a VNC viewer is connected to the desktop
                # (matches the old stack: opening noVNC shows a browser).
                if VNC_PORT in established_local_or_remote_ports():
                    self.start_chromium("VNC viewer connected")
                return

    # ---------------------------------------------------------- code info

    def code_info(self):
        """Which controller code is running: the baked image copy or a
        live copy fetched by the bootstrap (see bootstrap.py)."""
        source = os.environ.get("CHROME_CODE_SOURCE")
        if not source:
            here = os.path.dirname(os.path.abspath(__file__))
            source = "live" if here == os.path.abspath(LIVE_DIR) else "baked"
        ref = os.environ.get("CHROME_CODE_REF")
        sha = os.environ.get("CHROME_CODE_SHA")
        if source == "live" and (not ref or not sha):
            try:
                with open(CODE_INFO_PATH) as fh:
                    info = json.load(fh)
                ref = ref or info.get("ref")
                sha = sha or info.get("sha")
            except (OSError, ValueError):
                pass
        if source != "live":
            ref = ref or "baked"
            sha = sha or "baked"
        return {
            "code_source": source,
            "code_ref": ref,
            "code_sha": sha,
            "refresh_pending": os.path.exists(REFRESH_MARKER),
        }

    def request_exit(self, why):
        """Delayed exit for /restart and /refresh_code: the HTTP
        response is sent first, then (after ~1s, from a background
        thread) the shutdown flag ends the main loop, children are
        stopped, and the process exits 0. Docker's unless-stopped
        policy restarts the container."""
        log(f"EXIT REQUESTED: {why}; exiting in ~1s so Docker restarts "
            "the container")
        def _later():
            time.sleep(1.0)
            self.shutdown.set()
        threading.Thread(target=_later, daemon=True).start()

    # ---------------------------------------------------------- health

    def chromium_browser_version(self):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", CDP_BACKEND_PORT,
                                              timeout=2)
            conn.request("GET", "/json/version")
            resp = conn.getresponse()
            body = resp.read(65536)
            conn.close()
            if resp.status == 200:
                return json.loads(body.decode("utf-8", "replace")).get("Browser")
        except (OSError, ValueError):
            pass
        return None

    def health(self):
        now = time.time()
        sync_reaped(self.all_children())
        xvfb_up = self.xvfb.alive()
        vnc_proc = self.x11vnc.alive() if self.x11vnc else False
        novnc_proc = self.novnc.alive()
        backend_up = tcp_accepting(CDP_BACKEND_PORT, timeout=0.5) \
            if self.chromium_state in ("running", "starting") else False
        browser = self.chromium_browser_version() if backend_up else None
        with self.lock:
            state = self.chromium_state
            sessions = self.proxy_sessions
            failure = self.chromium_failure
            last_act = self.last_activity
        lock_status = self.profile_lock_status
        if self.chromium.alive():
            lock_status = "held-by-running-chromium"
        data = {
            "status": "ok",  # resolved below
            "controller": {
                "pid": os.getpid(),
                "uptime_seconds": round(now - STARTED_AT, 1),
                "started_at": STARTED_AT_ISO,
                "idle_seconds": IDLE_SECONDS,
                "profile_dir": PROFILE_DIR,
                "allowlist_enabled": bool(ALLOW_NETS),
                "allowlist_cidrs": [str(n) for n in ALLOW_NETS],
            },
            "xvfb": {
                "running": xvfb_up,
                "pid": self.xvfb.pid() if xvfb_up else None,
                "display": DISPLAY,
                "socket_present": os.path.exists(X_SOCKET),
            },
            "openbox": {
                "running": self.openbox.alive(),
                "pid": self.openbox.pid() if self.openbox.alive() else None,
            },
            "vnc": {
                "running": vnc_proc,
                "pid": self.x11vnc.pid() if (self.x11vnc and vnc_proc) else None,
                "port": VNC_PORT,
                "port_accepting": tcp_accepting(VNC_PORT, timeout=0.5),
            },
            "novnc": {
                "running": novnc_proc,
                "pid": self.novnc.pid() if novnc_proc else None,
                "port": NOVNC_PORT,
                "port_accepting": tcp_accepting(NOVNC_PORT, timeout=0.5),
            },
            "chromium": {
                "state": state,
                "pid": self.chromium.pid() if self.chromium.alive() else None,
                "idle_seconds": round(now - last_act, 1),
                "last_activity": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime(last_act)),
                "failure": failure,
                "log_tail": tail_lines(CHROMIUM_LOG, 20) if state == "failed"
                            else [],
            },
            "cdp_backend": {
                "port": CDP_BACKEND_PORT,
                "accepting": backend_up,
                "browser": browser,
            },
            "cdp_proxy": {
                "listening": self.proxy_listening,
                "port": CDP_PROXY_PORT,
                "active_sessions": sessions,
            },
            "control": {
                "listening": self.control_listening,
                "port": CONTROL_PORT,
            },
            # Factual, in-container view only: the host-side publish
            # (compose, via TAILNET_IP from deploy.sh) is NOT visible
            # from inside a bridge network and is not claimed here.
            # On ai-bridge the container normally has no 100.x
            # address; that is expected, not an error.
            "tailnet_bind": {
                "container_interfaces": [
                    {"interface": iface, "address": addr}
                    for iface, addr in enumerate_interface_addresses()
                ],
                "tailnet_address_visible_in_container":
                    choose_tailnet_address(enumerate_interface_addresses()),
                "host_publish_visible_from_container": False,
            },
            "profile_lock": lock_status,
            "last_lock_recovery": self.last_lock_recovery,
        }
        data.update(self.code_info())
        infra_ok = xvfb_up and data["vnc"]["port_accepting"] \
            and data["novnc"]["port_accepting"]
        if state == "parked":
            data["status"] = "parked" if infra_ok else "degraded"
        elif state == "running" and infra_ok and backend_up:
            data["status"] = "ok"
        else:
            data["status"] = "degraded"
        return data

    def all_children(self):
        kids = [self.xvfb, self.openbox, self.novnc, self.chromium]
        if self.x11vnc:
            kids.append(self.x11vnc)
        return kids

    def shutdown_all(self):
        log("shutting down children")
        self.chromium_desired = False
        self.chromium.stop(timeout=5.0)
        self.kill_chromium_leftovers()
        for child in reversed(self.infra):
            child.stop(timeout=3.0)


# Child needs a helper used by supervise_infra for backoff reset.
def _backoff_reset_due(self, now):
    return self.started_at is not None and now - self.started_at > 60 \
        and self.backoff != 1.0


Child.backoff_reset_due = _backoff_reset_due

STACK = Stack()


# ---------------------------------------------------------------- CDP proxy

def wait_for_backend():
    """Wait until the CDP backend actually serves /json/version.

    A bare TCP accept is not sufficient proof of readiness: when a
    Chrome is killed, its listening socket can outlive the browser
    process briefly (the fd is inherited by child processes), and
    such a socket accepts a connection and then closes it without
    answering -- a waking client connected in that window is dropped
    with no response. (Observed live in local testing: a knock sent
    in the same second a SIGKILL park completed was eaten exactly
    this way, while a knock a second later worked.) Requiring a
    complete, valid /json/version response filters that window out.
    """
    deadline = time.time() + BACKEND_WAIT_SECONDS
    while time.time() < deadline:
        if STACK.shutdown.is_set():
            return False
        if STACK.chromium_browser_version():
            return True
        time.sleep(0.5)
    return False


def _pipe(src, dst, stack):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle_cdp_client(client, addr):
    with STACK.lock:
        STACK.proxy_sessions += 1
        STACK.last_activity = time.time()
    try:
        STACK.start_chromium("CDP proxy connection")
        if not wait_for_backend():
            log(f"cdp proxy: backend did not come up for {addr}")
            return
        backend = socket.create_connection(("127.0.0.1", CDP_BACKEND_PORT),
                                           timeout=5)
        try:
            t = threading.Thread(target=_pipe, args=(client, backend, STACK),
                                 daemon=True)
            t.start()
            _pipe(backend, client, STACK)
        finally:
            backend.close()
    except OSError as exc:
        log(f"cdp proxy: session from {addr} ended with error: {exc}")
    finally:
        with STACK.lock:
            STACK.proxy_sessions -= 1
            STACK.last_activity = time.time()
        try:
            client.close()
        except OSError:
            pass


def cdp_proxy_loop():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", CDP_PROXY_PORT))
    server.listen(16)
    server.settimeout(1.0)
    STACK.proxy_listening = True
    log(f"cdp proxy listening on 0.0.0.0:{CDP_PROXY_PORT}, "
        f"backend {CDP_BACKEND_PORT}")
    while not STACK.shutdown.is_set():
        try:
            client, addr = server.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        if not ip_allowed(addr[0]):
            log(f"cdp proxy: rejected connection from {addr[0]} "
                "(not in CDP_ALLOW_CIDRS)")
            client.close()
            continue
        threading.Thread(target=handle_cdp_client, args=(client, addr),
                         daemon=True).start()
    server.close()
    STACK.proxy_listening = False


# ---------------------------------------------------------------- control

class ControlHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"control: {self.client_address[0]} {fmt % args}")

    def _send_json(self, code, payload):
        body = (json.dumps(payload, indent=2) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _allowed(self):
        if ip_allowed(self.client_address[0]):
            return True
        log(f"control: rejected {self.command} {self.path} from "
            f"{self.client_address[0]} (not in CDP_ALLOW_CIDRS)")
        self._send_json(403, {"error": "source address not in CDP_ALLOW_CIDRS"})
        return False

    def do_GET(self):
        if not self._allowed():
            return
        if self.path in ("/", "/health"):
            self._send_json(200, STACK.health())
        else:
            self._send_json(404, {"error": "not found",
                                  "paths": ["/health", "/launch", "/park",
                                            "/restart", "/refresh_code"]})

    def do_POST(self):
        if not self._allowed():
            return
        # Drain any request body so keep-alive stays sane.
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.path in ("/launch", "/wake"):
            STACK.start_chromium(f"control {self.path}")
            # Wait (bounded) so callers usually see the running state.
            deadline = time.time() + 90
            while time.time() < deadline and not STACK.shutdown.is_set():
                with STACK.lock:
                    state = STACK.chromium_state
                if state == "running" or state == "failed":
                    break
                time.sleep(0.5)
            self._send_json(200, STACK.health())
        elif self.path == "/park":
            STACK.park_chromium("control /park")
            self._send_json(200, STACK.health())
        elif self.path == "/restart":
            payload = STACK.health()
            payload["restarting"] = True
            self._send_json(200, payload)
            STACK.request_exit("POST /restart")
        elif self.path == "/refresh_code":
            try:
                os.makedirs(LIVE_DIR, exist_ok=True)
                with open(REFRESH_MARKER, "w") as fh:
                    fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()) + "\n")
                marker_written = True
            except OSError as exc:
                log(f"refresh_code: could not write marker: {exc}")
                marker_written = False
            payload = STACK.health()
            payload["refreshing"] = marker_written
            if not marker_written:
                self._send_json(500, payload)
                return
            self._send_json(200, payload)
            STACK.request_exit("POST /refresh_code (marker written; "
                               "bootstrap will fetch fresh code)")
        else:
            self._send_json(404, {"error": "not found",
                                  "paths": ["/health", "/launch", "/park",
                                            "/restart", "/refresh_code"]})


def control_loop():
    server = http.server.ThreadingHTTPServer(("0.0.0.0", CONTROL_PORT),
                                             ControlHandler)
    server.daemon_threads = True
    server.timeout = 1.0
    STACK.control_listening = True
    log(f"control server listening on 0.0.0.0:{CONTROL_PORT}")
    while not STACK.shutdown.is_set():
        server.handle_request()
    server.server_close()
    STACK.control_listening = False


# ---------------------------------------------------------------- main

def main():
    os.makedirs(PROFILE_DIR, exist_ok=True)
    signal.signal(signal.SIGCHLD, _sigchld_handler)

    def _shutdown(signum, frame):
        log(f"received signal {signum}; shutting down")
        STACK.shutdown.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log(f"controller starting (pid {os.getpid()}), profile={PROFILE_DIR}, "
        f"idle={IDLE_SECONDS}s, allowlist="
        f"{[str(n) for n in ALLOW_NETS] or 'disabled'}")

    STACK.start_infra()

    proxy_thread = threading.Thread(target=cdp_proxy_loop, daemon=True,
                                    name="cdp-proxy")
    proxy_thread.start()
    control_thread = threading.Thread(target=control_loop, daemon=True,
                                      name="control")
    control_thread.start()

    STACK.start_chromium("container boot")

    while not STACK.shutdown.is_set():
        sync_reaped(STACK.all_children())
        STACK.supervise_infra()
        STACK.supervise_chromium()
        time.sleep(1.0)

    STACK.shutdown_all()
    log("controller exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
