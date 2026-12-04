# chrome-remote-cdp — NAS Chrome for Rocky

One always-on Chromium on the Synology NAS (DS1517+) that **Prerak**
can see and use through a web desktop (noVNC), and that **Rocky** can
drive over the Chrome DevTools Protocol (CDP) through the Tailscale
path. One browser, one persistent profile: whatever Prerak logs into
in the window is what Rocky sees when he connects. The profile is
signed into Amazon, Yahoo and Monarch.

This repo replaces the previous hand-built stack (a shell entrypoint
plus a separate, unsupervised CDP proxy process, maintained by
in-place patches inside the running container). Everything lives
here now — image build, controller, compose, and this doc. There is
no in-place patching maintenance mode: code updates arrive through
the repo and the `refresh_code` mechanism described below.

> **Deployment gate:** nothing in this repo gets deployed to the NAS
> without Prerak's explicit go.

## Architecture

The stack is the classic, boring one — Xvfb + Chromium + x11vnc +
noVNC/websockify, fixed 1600x1000 screen, runs as root in the
container. Nothing streams adaptively, nothing needs Wayland or
ptrace (the Selkies/proot approach cannot launch apps on the
Synology kernel; do not revisit it).

### Process model

A tiny **bootstrap** shim is the image entrypoint. At every start it
decides which controller to run (see [Code refresh](#code-refresh)),
then `os.execve()`s it — the bootstrap does not stay resident, and
the **controller** (Python 3, standard library only) is PID 1 and
owns every lifecycle:

```
  host network namespace (network_mode: host — no Docker publishes)
  +---------------------------------------------------------------+
  | <tailscale-ip>:19222  CDP proxy --------+                     |
  | <tailscale-ip>:19224  control/health ---+-- controller (PID 1)|
  | 127.0.0.1:19222/19224 (same, on-box) ---+   |- supervisor     |
  | 0.0.0.0:6082   noVNC -> websockify -> x11vnc :15900 (loopback)|
  | Chromium backend CDP :9223 (loopback only, via the proxy)     |
  | children: Xvfb :99, openbox, x11vnc, websockify, Chromium     |
  | /config/profile  (volume, persists)                           |
  +---------------------------------------------------------------+
        Docker restart policy (unless-stopped) = watchdog
```

- **Supervision.** Xvfb, openbox, x11vnc and websockify are
  infrastructure children: started in order (Xvfb first, dependents
  after its display socket appears) and restarted with exponential
  backoff (1s doubling to 30s) if they die. Before every Xvfb start,
  the controller removes stale `/tmp/.X99-lock` and
  `/tmp/.X11-unix/X99` — built in, not a patch (see
  [Lock recovery](#lock-recovery)).
- **PID 1 duties.** The controller handles SIGTERM/SIGINT with a
  graceful child shutdown, and reaps zombies via a SIGCHLD handler.
  If the controller itself dies, the container dies with it and
  Docker restarts the whole stack — there is no side process that
  can fail silently while the container looks up. (In the old stack
  the CDP proxy was exactly such a process: during the 2026-12-03
  outage it accepted connections and dropped them instantly, and
  diagnosis took screenshots and guesswork.)
- **CDP proxy.** Integrated into the controller process (threads,
  not a process). A connection wakes Chromium if it is parked, waits
  up to 120s for the backend, then pipes bytes both ways. Chromium's
  own CDP port, 9223, binds host loopback only and is reachable only
  through the proxy.
- **Chromium lifecycle.** Chromium starts on container boot. It is
  parked after `IDLE_SECONDS` (default 900 = 15 minutes) with no
  established connection to the CDP backend (9223) or VNC (15900)
  and no active proxy session; established connections are detected
  by parsing `/proc/net/tcp`. It wakes on a CDP proxy connection, on
  `POST /launch`, or when a VNC viewer connects. Logins persist in
  the profile on the volume across parks, restarts and recreates.
  The 15-minute park exists because the Atom CPU is slow and
  Chromium need not run 24/7.
- **Failure surfacing.** If Chromium exits within seconds of launch
  or otherwise dies unexpectedly, the controller records state
  `failed` with the exit code and the tail of `/tmp/chromium.log`,
  reports both in `/health`, and retries with backoff (5s doubling
  to 120s) instead of crash-looping silently.

### Networking

The container uses **host networking** (`network_mode: host` in
compose). There are no Docker port publishes and the container joins
no Docker network — so there is no publish for Docker to program,
and the failure class that wedged the old stack on 2026-12-03 (a
specific-IP publish failing at endpoint-programming time and taking
all container networking down with it) does not exist here.

Because the container shares the host's network namespace, **every
listener's bind address is explicit in the controller**, and the
controller itself is the security gate:

- The controller **discovers the host's Tailscale IPv4 address
  in-process, by interface**: it enumerates the host's interfaces
  (interfaces named `tailscale*` preferred, else any address in
  Tailscale's CGNAT range `100.64.0.0/10`). The address is never
  configured anywhere — no env var, no `.env` line, nothing
  hardcoded.
- **CDP proxy (19222) and control (19224) bind only to that
  discovered address, plus `127.0.0.1`** (host loopback: on-box
  testing and the compose healthcheck; reachable only from the NAS
  itself). Never wildcard — CDP does not exist on the LAN.
- The discovery is **re-scanned every 10 seconds**. If the address
  appears, changes, or disappears, the tailscale listeners bind,
  rebind, or unbind accordingly — logged each time — with no
  container restart. If Tailscale is not up yet, those listeners
  simply stay down while everything else runs, and `/health`
  reports the state as `degraded` (see the Control API).

**The second Tailscale shape: DSM userspace mode.** Tailscale
comes in two shapes, and this stack reports both honestly:

- **TUN shape** (generic Linux): `tailscale0` is a real interface
  carrying the host's 100.x address. The interface discovery above
  finds it, the controller binds CDP/control to it, and `/health`
  reports mode `interface`.
- **Userspace shape** (DSM, and the shape this NAS actually
  runs): Tailscale on Synology runs in userspace-networking mode,
  so there is **no `tailscale0` interface and no 100.x address on
  the host at all** — interface discovery finds nothing, correctly.
  tailscaled is still up, and its netstack **forwards tailnet
  connections to the host's loopback listeners**, which is where
  the controller's loopback binds answer. To report this shape
  instead of reading `degraded` forever, the controller also reads
  tailscaled's own state through its **LocalAPI**: compose mounts
  the host's tailscaled socket read-only at
  `/var/run/tailscale/tailscaled.sock`, and every rescan issues
  `GET /localapi/v0/status` over it (a read — the only LocalAPI
  call the controller ever makes; see SECURITY for the capability
  note). `/health` then reports mode `userspace`, the Tailscale
  address from tailscaled itself, and `via_loopback: true`. If
  the LocalAPI answers but tailscaled is not running/ready the
  mode is `down`; if the socket is unavailable the mode is
  `unknown` and behavior is exactly the pre-LocalAPI behavior.
- **noVNC binds `0.0.0.0:6082`** — Prerak's eyes, password-protected,
  reachable from LAN and tailnet, as the old wildcard 6082 publish
  was.
- **x11vnc (15900) and Chromium's backend CDP (9223) bind host
  loopback only.** VNC uses a nonstandard port so it cannot collide
  with anything else on the host.

The standalone `discover_tailnet_ip.py` in this repo performs the
same address selection on the host; it is an operator diagnostic
(run it on the NAS to see what the controller should discover),
not part of the run path.

## Ports

All ports are host ports (host networking — nothing is published).

| Bind | Port | What |
|---|---|---|
| `<tailscale-ip>` + `127.0.0.1` | 19222 | CDP proxy (Rocky's hands) |
| `<tailscale-ip>` + `127.0.0.1` | 19224 | Control/health API |
| `0.0.0.0` | 6082 | noVNC web desktop (Prerak's eyes), password-protected |
| `127.0.0.1` | 9223 | Chromium's real CDP, via the proxy only |
| `127.0.0.1` | 15900 | x11vnc, via websockify only |

(6080 and 6081 were already taken on the NAS, hence 6082 for noVNC.
The tailscale address is whatever the controller currently reports
in `/health`'s `tailscale` block; at the time of writing the NAS's
tailnet address is 100.82.146.46, as an example only — it is not
configured anywhere. In the DSM userspace shape the
`<tailscale-ip>` binds do not exist — there is no such address on
the host to bind — and the `127.0.0.1` binds are the delivery
path, reached from the tailnet through tailscaled's netstack
forwarding.)

## Deploy

Nothing here deploys without Prerak's go — see the gate note at the
top. When he gives it:

1. Check this repo out in the NAS stack directory (clone it, or
   copy the repo contents) — the stack runs from the checkout,
   like the other NAS stacks. House convention: directory,
   compose project, service and container are all named
   `nas-chrome`. Host-network stacks work in Dockge / Container
   Manager as-is; no external network needs to exist.
2. Create the checkout's `.env` file (copy `.env.example`; or use
   Dockge's environment editor) and set `VNC_PASSWORD` — NAS-side
   only; never commit it, never send it anywhere. Letters, digits
   and simple symbols. Optionally set `IDLE_SECONDS` and
   `CHROME_REF`. That is the whole configuration: there is no
   address to set, the controller discovers the Tailscale address
   itself.
3. Start the stack from the checkout:
   ```sh
   docker compose up -d --build
   ```
   (or Dockge's Up button). First start builds the image on the
   NAS (Debian + Chromium from apt; slow on the Atom, once).
4. Verify before calling it done:
   - `curl http://127.0.0.1:19224/health` on the NAS — every layer
     reported. On this NAS (DSM userspace Tailscale) the
     `tailscale` block should show mode `userspace`, the NAS's
     100.x address, `via_loopback` true, and
     `localapi_backend_state` `Running`; status `ok` once Chromium
     is up. (On a TUN-shape host it instead shows mode `interface`
     with `cdp_bound` and `control_bound` true.)
   - `curl http://<tailscale-ip>:19224/health` from another
     tailnet device — answers; and `ss -tlnp | grep -E '19222|19224'`
     on the NAS shows both ports bound to loopback (and, in the
     TUN shape, the tailscale address) only, never `0.0.0.0`.
   - Open `http://<nas>:6082/vnc.html`, enter the VNC password,
     confirm Chromium is on screen.
   - Tell Rocky it's up; he verifies the CDP side through the
     tailnet path himself (a `/json/version` fetch through the
     proxy, then a test drive).
5. Logins: Prerak signs into sites in the web desktop. Sessions live
   in `/volume2/PRERAK/nas-chrome/config/profile` on the NAS and
   persist across parks, restarts and recreates.

The existing profile volume is reused as-is: the compose file mounts
the same `/volume2/PRERAK/nas-chrome/config` at `/config`, and the
profile directory is `/config/profile`, exactly as in the old stack.

## Control API

Base URL: `http://<tailscale-ip>:19224` from the tailnet, or
`http://127.0.0.1:19224` on the NAS itself. All responses are JSON.
`GET /health` always returns HTTP 200 when the controller is alive —
`parked` is a healthy state, so callers (and the compose
healthcheck, which runs against host loopback) read the `status`
field rather than treating a stopped Chromium as an outage.

### `GET /health` (also `GET /`)

Reports each layer separately, so a failure is diagnosable in one
call:

```json
{
  "status": "ok | degraded | parked",
  "controller": {"pid": 1, "uptime_seconds": 123.4,
                 "started_at": "...", "idle_seconds": 900,
                 "profile_dir": "/config/profile",
                 "allowlist_enabled": false, "allowlist_cidrs": []},
  "xvfb":    {"running": true, "pid": 12, "display": ":99",
              "socket_present": true},
  "openbox": {"running": true, "pid": 20},
  "vnc":     {"running": true, "pid": 21, "port": 15900,
              "port_accepting": true},
  "novnc":   {"running": true, "pid": 22, "port": 6082,
              "port_accepting": true},
  "chromium": {"state": "running | parked | starting | failed",
               "pid": 34, "idle_seconds": 12.0,
               "last_activity": "...", "failure": null,
               "log_tail": []},
  "cdp_backend": {"port": 9223, "accepting": true,
                  "browser": "Chrome/..."},
  "cdp_proxy":   {"listening": true, "port": 19222,
                  "binds": ["100.x.x.x", "127.0.0.1"],
                  "active_sessions": 0},
  "control":     {"listening": true, "port": 19224,
                  "binds": ["100.x.x.x", "127.0.0.1"]},
  "tailscale":   {"interface": "tailscale0",
                  "address": "100.x.x.x",
                  "cdp_bound": true, "control_bound": true,
                  "mode": "interface",
                  "localapi_backend_state": "Running"},
  "profile_lock": "none | stale-cleared | held-by-running-chromium",
  "last_lock_recovery": null,
  "code_source": "baked | live",
  "code_ref": "refs/heads/main | baked",
  "code_sha": "<sha> | baked",
  "refresh_pending": false
}
```

Reading it: `status` is `ok` only when infrastructure is up,
Chromium is `running`, the backend accepts, **and** the tailscale
side is healthy for the host's shape (bound to the address in
`interface` mode, loopback listeners up in `userspace` mode);
`parked` when all of that holds and Chromium is intentionally
parked; `degraded` for everything else (starting, failed, a dead
layer, or tailscale `down`/`unknown` — CDP and control are then
unreachable from the tailnet, which is a real degradation, while
the loopback listeners keep the stack diagnosable from the NAS
itself). `chromium.failure` and `chromium.log_tail` are populated
only in the `failed` state.

The `tailscale` block is the controller's actual state, not a
claim about configuration. Its `mode` field names the shape:

- `interface` — an address was discovered on a host interface
  (TUN shape). `interface`/`address` are what the in-process
  discovery currently finds, and `cdp_bound`/`control_bound` are
  whether each listener is really bound to that address right
  now. If they disagree with expectations, run
  `python3 discover_tailnet_ip.py` on the NAS to see the same
  selection from the host side.
- `userspace` — no interface address exists (DSM shape), but
  tailscaled's LocalAPI reports `Running` with a Tailscale IPv4.
  `address` is that address (from tailscaled, not from an
  interface); `cdp_bound`/`control_bound` stay literally `false`
  — nothing is bound to that address — and `via_loopback: true`
  states the actual delivery path: tailscaled's netstack forwards
  tailnet connections to the loopback listeners.
- `down` — the LocalAPI answered but tailscaled is not `Running`
  (or has no Tailscale IPv4), and no interface address exists.
- `unknown` — no interface address and the LocalAPI is
  unavailable (socket missing/unreadable). This is also the mode
  on any host where the socket mount is absent.

`localapi_backend_state` is tailscaled's `BackendState` string
from the last LocalAPI read, or `null` when the LocalAPI is
unavailable.

```sh
curl -s http://<tailscale-ip>:19224/health
```

### `POST /launch` (alias `POST /wake`)

Starts Chromium if parked (no-op if already running) and returns the
health JSON, waiting up to 90s so the response usually shows the
`running` state.

### `POST /park`

Parks Chromium now (intended for ops and testing; the idle timer
will do it on its own otherwise). Returns the health JSON.

### `POST /restart`

Responds with the health JSON plus `"restarting": true`, flushes
it, then — after ~1s, from a background thread — the controller
shuts down its children and exits with code 0. Docker's
`unless-stopped` policy restarts the container on any exit that
isn't an explicit stop, so the whole stack comes back. Purpose:
Rocky can bounce the stack remotely in one call instead of asking
Prerak. The request is logged prominently (`EXIT REQUESTED`).

### `POST /refresh_code`

Writes the refresh marker, responds with the health JSON plus
`"refreshing": true` (including the current `code_source`/`code_ref`/
`code_sha`), then exits exactly like `/restart`. On the next start
the bootstrap fetches fresh code before exec'ing the controller —
see [Code refresh](#code-refresh). Purpose: code updates never
require asking Prerak to redeploy by hand.

## Code refresh

Modeled on the house pattern (the Monarch MCP's refresh_code):

- The image carries a baked copy of the controller at
  `/app/controller.py`. A fetched **live** copy lives at
  `/app-live/controller.py` (the container's writable layer).
- At every start, the bootstrap checks for the marker file
  `/app-live/refresh-requested`:
  - **Marker present:** download
    `https://github.com/prerak-proof/chrome-remote-cdp/archive/<CHROME_REF>.zip`
    (default ref `refs/heads/main`; the repo is public, no token),
    extract every top-level `.py` file into `/app-live/`, verify
    each with `py_compile`, record the ref + commit sha
    (best-effort, from the GitHub API) into
    `/app-live/code-info.json`, delete the marker, exec the live
    copy. If the download or verification fails, it logs loudly,
    deletes the marker, and falls back to the last live copy if one
    exists and compiles, else the baked copy.
  - **No marker:** exec the live copy if present, else the baked
    copy.
- `/health` reports which code is running: `code_source`
  (`baked`|`live`), `code_ref`, `code_sha`, `refresh_pending`.
- `CHROME_ARCHIVE_URL` overrides the archive URL (an exact URL,
  `file://` included) — a test/ops knob, used by the local fixture
  test so the mechanism can be proven without the real repo.
- A recreate wipes `/app-live` (writable layer), returning the
  container to the baked code until the next refresh. An image
  rebuild is only needed to change the baked fallback (or the
  bootstrap itself, or system packages).

Security notes for refresh are in [SECURITY](#security).

## Park/wake behavior

- Chromium starts on container boot.
- Park: after `IDLE_SECONDS` (default 900) with no established TCP
  connection to 9223 or 15900 and no active CDP proxy session, the
  controller terminates Chromium (SIGTERM, then SIGKILL after 5s,
  plus any leftover processes still holding the debugging port).
  Xvfb, VNC, noVNC, the proxy and the control server stay up — they
  are tiny; Chromium is the expensive part on the Atom.
- Wake: a connection to the CDP proxy (19222), `POST /launch`, or a
  VNC viewer connecting. Wake after park is a cold start; on the
  Atom that can take tens of seconds. The proxy waits up to 120s
  for the backend before dropping the waking connection.
- The profile (and therefore all logins) is untouched by parking.

## Lock recovery

Two stale-lock failure modes from the old stack are handled by the
controller as a designed lifecycle mechanism:

- **X lock.** A container restart can leave the old Xvfb's
  `/tmp/.X99-lock` behind; Xvfb then refuses to start ("Server is
  already active for display 99") and openbox, x11vnc and Chromium
  cascade-fail. Before every Xvfb start, if no Xvfb is running, the
  controller removes `/tmp/.X99-lock` and `/tmp/.X11-unix/X99`.
- **Chromium profile lock.** A hard-killed Chromium leaves
  `SingletonLock` (a symlink to `hostname-pid`), `SingletonCookie`
  and `SingletonSocket` in the profile. On the next launch Chromium
  shows a "profile is in use — click to unlock" dialog and CDP never
  comes up; in the 2026-12-03 outage Prerak had to unlock it by hand
  in the web desktop. Now, before every Chromium launch, if
  Chromium is not running the controller inspects `SingletonLock`:
  if its PID is not a live process in this container, is
  unparseable, or belongs to a live non-Chromium process (PID
  reuse), it removes all three files and logs the recovery. The
  event is reported in `/health` as `last_lock_recovery` (time,
  lock target, PID, reason, files removed) and `profile_lock`
  becomes `stale-cleared`. If Chromium **is** running, the lock is
  never touched (`profile_lock: held-by-running-chromium`).

## Configuration

All configuration is environment variables (compose or `.env`); see
`.env.example`. There is deliberately **no address configuration**:
the Tailscale address is discovered by the controller at runtime.

| Variable | Default | Meaning |
|---|---|---|
| `VNC_PASSWORD` | (empty) | x11vnc password. Empty = no password + a warning in the log. NAS-side only. |
| `IDLE_SECONDS` | 900 | Idle time before Chromium parks. |
| `CHROME_REF` | `refs/heads/main` | Repo ref the bootstrap fetches on a refresh. |
| `CDP_ALLOW_CIDRS` | (empty) | Optional source allowlist for the CDP/control listeners (loopback always allowed). Meaningful under host networking (source IPs are real); the bind itself is the primary gate — see SECURITY. |
| `PROFILE_DIR` | `/config/profile` | Chromium user-data dir. |
| `CDP_PROXY_PORT` / `CONTROL_PORT` / `NOVNC_PORT` / `VNC_PORT` / `CDP_BACKEND_PORT` | 19222 / 19224 / 6082 / 15900 / 9223 | Host ports (overrides are for local testing and collision avoidance; leave alone on the NAS unless a port is taken). |
| `RESCAN_SECONDS` | 10 | How often the controller re-scans the host interfaces for the Tailscale address and re-reads the tailscaled LocalAPI. |
| `TAILSCALE_SOCKET_HOST` | `/var/packages/Tailscale/var/tailscaled.sock` | Compose-side: host path of tailscaled's LocalAPI socket, mounted read-only into the container. Set to `/var/run/tailscale/tailscaled.sock` on generic Linux. |
| `TAILSCALE_SOCKET` | `/var/run/tailscale/tailscaled.sock` | In-container path of the LocalAPI socket the controller reads. |
| `CHROMIUM_BIN` | `chromium` | Chromium executable name. |
| `CHROME_ARCHIVE_URL` | (empty) | Exact archive URL override for refresh (test/ops knob). |

## Ops runbook

- **Logs:** `docker logs nas-chrome` (Dockge shows the same). The
  controller logs every child start/exit/restart, every park/wake
  with its reason, every lock recovery, every allowlist rejection,
  every tailscale bind/unbind/rebind with the address, and every
  restart/refresh exit request, with UTC timestamps. The
  bootstrap logs which code it exec'd and why. Chromium's own output
  goes to `/tmp/chromium.log` inside the container; its tail is
  included in `/health` when Chromium is in the `failed` state.
- **Is it healthy?** One call:
  `curl -s http://<tailscale-ip>:19224/health` from the tailnet, or
  `curl -s http://127.0.0.1:19224/health` on the NAS itself. Read
  `status` first, then the layer that disagrees. If `status` is
  `degraded` and everything else is up, check the `tailscale`
  block's `mode`: `down` means tailscaled itself is not up/logged
  in on the NAS — fix Tailscale and the state recovers on its own
  within ~10 seconds; `unknown` means the controller cannot read
  the LocalAPI socket (check the compose socket mount) and found
  no interface address either. On this NAS, `userspace` with
  status `ok`/`parked` is the healthy steady state. Compare with
  the old world: no screenshots, no guessing which side process
  died.
- **Start / restart the stack:** `docker compose up -d` in the
  checkout (or Dockge). There is nothing network-related to
  configure or refresh — the controller discovers the address on
  every start and keeps discovering while it runs.
- **Bounce the stack remotely:** `POST /restart`. A plain container
  restart in Dockge also works; the controller shuts children down
  on SIGTERM, and on the way back up it clears stale X locks and
  recovers the profile lock unattended.
- **Deploy new controller code:** push to the repo, then
  `POST /refresh_code`. Verify with `/health`: `code_source: live`
  and the new `code_sha`. No NAS visit, no image rebuild.
- **Recreate the container:** safe at any time (compose/Dockge).
  The profile volume is untouched by a recreate. Note a recreate
  also wipes `/app-live`, so the container comes up on the baked
  code until the next refresh.
- **Profile backup:** the whole login state is the directory
  `/volume2/PRERAK/nas-chrome/config` on the NAS. Copy it while the
  container is stopped (or accept a possibly-inconsistent copy while
  running). Restore = put the directory back and start the stack
  (`docker compose up -d` in the checkout).
- **Force Chromium up/down now:** `POST /launch` / `POST /park`.
  To see it, open the noVNC page.
- **Tests:** unit tests for the discovery and listener logic:
  `python3 -m unittest discover -s tests`. Smoke test against a
  running stack (health, park, wake-on-knock, launch; add
  `--include-restart` for the restart cycle) — loopback URLs work
  on the NAS itself:
  `python3 tests/smoke_test.py --control-url http://127.0.0.1:19224 --cdp-url http://127.0.0.1:19222`

## SECURITY

CDP has **no authentication**: anyone who can open a connection to
port 19222 owns the browser and its logged-in profile. The control
port (19224) is unauthenticated too — it can launch/park Chromium,
restart the container, trigger a code refresh, and discloses stack
state. Where those ports **exist** is therefore the security model.

### Chosen design: host networking, bind only to Tailscale

The container runs with `network_mode: host` (Prerak's call,
2026-12-03) and joins no Docker network; there are no port
publishes at all. The controller binds the CDP proxy and the
control server **only** to the host's Tailscale IPv4 address —
which it discovers itself, in-process, by enumerating the host's
interfaces — plus host loopback. Consequences:

- **CDP does not exist on the LAN.** There is no listener on the
  NAS's LAN address for CDP or control, at any moment, in any
  state. When Tailscale is down there is no tailscale listener
  either — the failure mode is absence, not exposure.
- **There is no Docker publish to wedge.** The 2026-12-03 outage
  was Docker failing to program a specific-IP publish and taking
  all container networking down. With no publishes, endpoint
  programming for this stack does not exist.
- **The address is never configured anywhere.** No env var, no
  `.env` line, no hardcoded value that can go stale. Discovery is
  re-run every 10 seconds for the life of the container, so an
  address that appears later (Tailscale starting after the
  container) or changes is picked up automatically.

**Host-networking tradeoffs, stated honestly:**

- The container **shares the host's network namespace**. Its
  loopback binds *are* the host's loopback binds (that is how the
  healthcheck and on-box diagnosis work), and anything in the
  container that bound a wildcard would be listening on the host's
  interfaces. That is why every listener's bind is explicit in the
  controller — CDP/control: tailscale + loopback; backend and VNC:
  loopback; noVNC: wildcard, deliberately, password-protected —
  and why `/health` reports the actual binds so they are auditable
  in one call.
- **Port collisions are the operator's problem.** The container's
  ports are host ports. The defaults (19222, 19224, 6082, 15900,
  9223) were chosen to avoid what is already on the NAS (VNC moved
  to the nonstandard 15900 for exactly this reason), and every one
  of them is env-tunable if the host grows a conflict.
- Any process on the host can reach the loopback binds — that is
  what loopback means on a single-user NAS, and it is the same
  trust the old stack placed in the NAS itself.

Also standing:

- **noVNC on 6082** binds wildcard, reachable from LAN and
  tailnet. It is protected by `VNC_PASSWORD`. Set a real one.
- **Never port-forward 19222, 19224 or 6082 on the router**, and do
  not put them behind Tailscale Funnel.
- **`CDP_ALLOW_CIDRS`** is an optional in-controller source
  allowlist for the CDP/control listeners. Under host networking
  the source IP the controller sees is the real client address
  (no Docker NAT in between), so unlike the old published-port
  design this list is meaningful — but it remains an extra, not
  the gate. The bind is the gate.
- **The tailscaled LocalAPI socket is a capability, stated
  plainly.** Compose mounts the host's `tailscaled.sock`
  read-only so the controller can read Tailscale's state for
  `/health`. LocalAPI access is gated by the connecting process's
  uid, not by what the API method does: this container runs as
  root, and root on the socket has write-level LocalAPI access
  (it could, in principle, reconfigure or shut down tailscaled).
  The `:ro` mount flag protects the socket *file*, not the API.
  The controller only ever issues `GET /localapi/v0/status` —
  that restraint is by code, auditable in `controller.py`, not by
  enforcement. Accepting this mount means accepting that code
  running as root in this container could administer the NAS's
  Tailscale; that is the same trust already placed in the
  container via host networking and the code-refresh path below.
- **Code refresh trust boundary.** `POST /refresh_code` makes the
  container download and run code from this repo at `CHROME_REF`.
  Anyone who can reach the control port can trigger a refresh or a
  restart — that is the same trust boundary as CDP itself
  (tailnet + host loopback only), and it is why the control port
  must never be bound beyond it. A compromised repo ref would be
  remote code execution in the container: the ref is pinned by env
  (default `refs/heads/main`), the repo is Prerak's, and fetches go
  over HTTPS from GitHub. Treat push access to this repo as root
  access to this container, because it is.

### Alternatives evaluated

- **Bridge network + specific-IP publish of the tailnet address —
  superseded.** That was both the original stack and an interim
  design of this rebuild (address in `.env`, discovered on the
  box). It carries the 2026-12-03 wedge class: Docker can fail to
  program the publish when the address is not assigned, taking
  all container networking down. Prerak's host-networking call
  removes the publish entirely.
- **Tailscale inside the container — not chosen.** A second
  Tailscale identity, its own auth state to manage, and another
  daemon to supervise, to give the *container* an address — when
  the goal is to bind the *host's* existing address.
- **Wildcard CDP bind — rejected.** It would put unauthenticated,
  profile-owning CDP on the LAN at the NAS's LAN IP. The chosen
  design never binds CDP to a LAN-reachable address.

### Standing rules

- `VNC_PASSWORD` is set on the NAS only (stack `.env`), never
  committed to this (public) repo, never sent to Rocky.
- No secrets of any kind in this repo.
- There is no address configuration to keep in sync — if the
  controller's discovered address ever looks wrong, the evidence
  is `/health`'s `tailscale` block and
  `python3 discover_tailnet_ip.py` on the NAS.
- If `ss -tlnp` on the NAS ever shows 19222/19224 bound to
  anything other than the tailscale address and loopback, treat
  CDP as exposed and stop the stack until it's understood.

## History

- 2026-11-28: original stack built (Xvfb + Chromium + x11vnc/noVNC,
  shell entrypoint supervisor, separate CDP proxy process,
  tailnet-IP-only CDP publish with the address hardcoded in
  compose). Selkies/linuxserver plan abandoned the same day (proot
  cannot ptrace on the Synology kernel).
- 2026-11-28 → 12-03: maintenance by in-place `sed` patches to the
  running container's entrypoint (`--test-type`; stale X lock
  removal). Patches survived restarts, not recreates.
- 2026-12-03: outage. The tailnet-IP publish failed to bind and
  wedged all container networking; after a recreate the in-place
  patches were gone and a stale profile `SingletonLock` left
  Chromium stuck on an unlock dialog until Prerak cleared it by
  hand. The CDP proxy's silent failure mode made diagnosis slow.
- This rebuild: controller as PID 1 owning supervision, the CDP
  proxy and the control/health port; lock recovery built in;
  `POST /restart` and bootstrap `refresh_code` so Rocky can bounce
  and update the stack remotely; everything in this repo, nothing
  patched in place. The networking went through three interim
  shapes the same day (a `deploy.sh` that discovered the address
  into `.env`; then a set-once `.env` address on the house
  `ai-bridge` network) before the final decision below.
- 2026-12-03 (evening): final networking decision (Prerak): **host
  networking, bind only to Tailscale.** The container uses
  `network_mode: host`, joins no Docker network, and publishes
  nothing; the controller discovers the host's Tailscale address
  in-process and binds CDP/control to it (plus loopback), re-
  scanning every 10 seconds. No address is configured anywhere.
- 2026-12-04: deployed on the NAS, and the deploy surfaced the
  second Tailscale shape: DSM runs tailscaled in
  userspace-networking mode — no `tailscale0`, no host 100.x
  address — so interface discovery found nothing and `/health`
  read `degraded` permanently, even though the stack worked
  (tailscaled's netstack forwards tailnet connections to the
  loopback listeners). Health-reporting fix (Prerak approved):
  compose mounts tailscaled's LocalAPI socket read-only; the
  controller reads `GET /localapi/v0/status` on every rescan and
  reports a `mode` (`interface` | `userspace` | `down` |
  `unknown`). In `userspace` mode, loopback listeners up =
  healthy. See Networking and SECURITY (the socket is a
  capability, not just a read).
