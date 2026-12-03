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
here now — image build, controller, compose, deploy tooling, and
this doc. There is no in-place patching maintenance mode: code
updates arrive through the repo and the `refresh_code` mechanism
described below.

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
  host                                   container (ai-bridge net)
  -----------------        +--------------------------------------+
  nas:6082  (noVNC)  ----> | websockify :6080 -> x11vnc :5900     |
  100.x:19222 (CDP)  ----> | controller (PID 1)                   |
  100.x:19224 (ctl)  ----> |   |- CDP proxy thread      :9222     |
                           |   |- control server thread :9224     |
                           |   |- supervisor thread               |
                           |   |- children: Xvfb :99, openbox,    |
                           |      x11vnc, websockify, Chromium    |
                           |      (backend CDP :9223, internal)   |
                           | /config/profile  (volume, persists)  |
                           +--------------------------------------+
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
  not a process). Listens on container port 9222. A connection wakes
  Chromium if it is parked, waits up to 120s for the backend, then
  pipes bytes both ways. Chromium's own CDP port, 9223, is
  container-internal and never published.
- **Chromium lifecycle.** Chromium starts on container boot. It is
  parked after `IDLE_SECONDS` (default 900 = 15 minutes) with no
  established connection to the CDP backend (9223) or VNC (5900) and
  no active proxy session; established connections are detected by
  parsing `/proc/net/tcp`. It wakes on a CDP proxy connection, on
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

The container joins the external **`ai-bridge`** Docker network —
the house pattern, the same as the other NAS MCP stacks (see the
Yahoo Portfolios MCP compose file). Inside the container, listeners
bind 0.0.0.0 as in the old stack. The host-side publishing is where
the security lives, and it is set up at deploy time:

- `deploy.sh` discovers the NAS's tailnet IPv4 address **on the
  box** (the `tailscale` CLI if present, else
  `discover_tailnet_ip.py`, a stdlib Python script that enumerates
  interfaces and selects the address in Tailscale's CGNAT range
  `100.64.0.0/10`) and writes it into the stack's `.env` as
  `TAILNET_IP`. No address is hardcoded anywhere in compose or code.
- Compose publishes the CDP proxy and the control port bound to
  that address only:
  `"${TAILNET_IP:-127.0.0.1}:19222:9222"` and
  `"${TAILNET_IP:-127.0.0.1}:19224:9224"`.
- The `127.0.0.1` default is the fail-safe for when `.env` has not
  been generated yet (for example, someone presses Up in Dockge
  directly): loopback always exists, so it can never wedge Docker's
  endpoint programming, and CDP stays unexposed until `deploy.sh`
  supplies the real tailnet IP.
- If discovery finds **no** 100.x address, `deploy.sh` fails
  closed: loud error, stack not started. It never falls back to a
  wildcard publish for CDP.
- noVNC stays a plain wildcard publish, `"6082:6080"`,
  password-protected — the same as before; it worked throughout
  the 2026-12-03 outage.

**`deploy.sh` is the documented start path.** A plain Dockge
recreate with a stale `.env` is the one path that can reintroduce a
stale bind (see SECURITY for the residual risk), so: start with
`deploy.sh`, and re-run it after any tailnet IP change.

## Ports

| Host publish | Container port | What |
|---|---|---|
| `<nas>:6082` (wildcard) | 6080 | noVNC web desktop (Prerak's eyes), password-protected |
| `<tailnet-ip>:19222` | 9222 | CDP proxy (Rocky's hands) |
| `<tailnet-ip>:19224` | 9224 | Control/health API |
| — | 9223 | Chromium's real CDP, container-internal |
| — | 5900 | x11vnc, container-internal |

(6080 and 6081 were already taken on the NAS, hence host 6082 for
noVNC. The current tailnet address is whatever `deploy.sh` last
wrote into the stack `.env`; at the time of writing the NAS's
tailnet address is 100.82.146.46, as an example only — it is not
configured anywhere.)

## Deploy

Nothing here deploys without Prerak's go — see the gate note at the
top. When he gives it:

1. Get this repo onto the NAS stack directory (clone it, or copy the
   repo contents). House convention: directory, compose project,
   service and container are all named `nas-chrome`. The `ai-bridge`
   external network must exist on the NAS (it already does — the
   other MCP stacks use it).
2. Set `VNC_PASSWORD` in the stack's `.env` file (copy
   `.env.example`; or use Dockge's environment editor). NAS-side
   only; never commit it, never send it anywhere. Letters, digits
   and simple symbols. Optionally set `IDLE_SECONDS` and
   `CHROME_REF`.
3. Start the stack with the deploy script, **not** Dockge's Up
   button:
   ```sh
   ./deploy.sh
   ```
   It discovers the tailnet IP, writes `TAILNET_IP` into `.env`
   (preserving `VNC_PASSWORD` and any other lines), and runs
   `docker compose up -d`. First start builds the image on the NAS
   (Debian + Chromium from apt; slow on the Atom, once). If it
   prints the fail-closed error, Tailscale is not up on the NAS —
   fix that and re-run.
4. Verify before calling it done:
   - `curl http://<tailnet-ip>:19224/health` — every layer
     reported; status `ok` once Chromium is up.
   - `ss -tlnp | grep -E '19222|19224'` on the NAS shows both ports
     bound to the tailnet address only. (The controller cannot
     verify the host-side bind from inside the container — see
     `tailnet_bind` under the Control API — so this host-side check
     is part of deployment verification, done by whoever deploys.)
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

Dockge note: the stack remains visible/managable in Dockge, and
`.env` lives in the stack directory where Dockge expects it. Just
remember the rule above — start (and restart after network
changes) via `deploy.sh`, because Dockge's Up uses whatever
`TAILNET_IP` is already in `.env`.

## Control API

Base URL: `http://<tailnet-ip>:19224`. All responses are JSON.
`GET /health` always returns HTTP 200 when the controller is alive —
`parked` is a healthy state, so callers (and the compose
healthcheck, which runs inside the container) read the `status`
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
  "vnc":     {"running": true, "pid": 21, "port": 5900,
              "port_accepting": true},
  "novnc":   {"running": true, "pid": 22, "port": 6080,
              "port_accepting": true},
  "chromium": {"state": "running | parked | starting | failed",
               "pid": 34, "idle_seconds": 12.0,
               "last_activity": "...", "failure": null,
               "log_tail": []},
  "cdp_backend": {"port": 9223, "accepting": true,
                  "browser": "Chrome/..."},
  "cdp_proxy":   {"listening": true, "port": 9222,
                  "active_sessions": 0},
  "control":     {"listening": true, "port": 9224},
  "tailnet_bind": {
      "container_interfaces": [{"interface": "eth0",
                                "address": "172.x.x.x"}],
      "tailnet_address_visible_in_container": null,
      "host_publish_visible_from_container": false},
  "profile_lock": "none | stale-cleared | held-by-running-chromium",
  "last_lock_recovery": null,
  "code_source": "baked | live",
  "code_ref": "refs/heads/main | baked",
  "code_sha": "<sha> | baked",
  "refresh_pending": false
}
```

Reading it: `status` is `ok` only when infrastructure is up,
Chromium is `running` and the backend accepts; `parked` when
infrastructure is up and Chromium is intentionally parked;
`degraded` for everything else (starting, failed, a dead layer).
`chromium.failure` and `chromium.log_tail` are populated only in the
`failed` state.

`tailnet_bind` is deliberately factual and limited: it reports the
**container's own** interface addresses and whether a 100.x address
is visible in-container. On a bridge network it normally is **not**
— the tailnet address lives on the host, and the publish that binds
it is a host-side Docker construct the controller cannot see. The
controller does not claim to verify the host-side bind; verifying
it is a deployment step on the NAS (`ss -tlnp`, step 4 above).

```sh
curl -s http://<tailnet-ip>:19224/health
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
  connection to 9223 or 5900 and no active CDP proxy session, the
  controller terminates Chromium (SIGTERM, then SIGKILL after 5s,
  plus any leftover processes still holding the debugging port).
  Xvfb, VNC, noVNC, the proxy and the control server stay up — they
  are tiny; Chromium is the expensive part on the Atom.
- Wake: a connection to the CDP proxy (9222), `POST /launch`, or a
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
`.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `VNC_PASSWORD` | (empty) | x11vnc password. Empty = no password + a warning in the log. NAS-side only. |
| `TAILNET_IP` | (written by deploy.sh) | Host tailnet address the CDP/control ports publish on. Never hand-edit; re-run `deploy.sh` to refresh it. |
| `IDLE_SECONDS` | 900 | Idle time before Chromium parks. |
| `CHROME_REF` | `refs/heads/main` | Repo ref the bootstrap fetches on a refresh. |
| `CDP_ALLOW_CIDRS` | (empty) | EXPERIMENTAL, not reliable here — see SECURITY. Optional in-controller source allowlist for 9222/9224. |
| `PROFILE_DIR` | `/config/profile` | Chromium user-data dir. |
| `CDP_PROXY_PORT` / `CDP_BACKEND_PORT` / `CONTROL_PORT` / `VNC_PORT` / `NOVNC_PORT` | 9222 / 9223 / 9224 / 5900 / 6080 | Container ports (overrides are for local testing; leave alone on the NAS). |
| `CHROMIUM_BIN` | `chromium` | Chromium executable name. |
| `CHROME_ARCHIVE_URL` | (empty) | Exact archive URL override for refresh (test/ops knob). |

## Ops runbook

- **Logs:** `docker logs nas-chrome` (Dockge shows the same). The
  controller logs every child start/exit/restart, every park/wake
  with its reason, every lock recovery, every allowlist rejection,
  and every restart/refresh exit request, with UTC timestamps. The
  bootstrap logs which code it exec'd and why. Chromium's own output
  goes to `/tmp/chromium.log` inside the container; its tail is
  included in `/health` when Chromium is in the `failed` state.
- **Is it healthy?** One call:
  `curl -s http://<tailnet-ip>:19224/health`. Read `status` first,
  then the layer that disagrees. Compare with the old world: no
  screenshots, no guessing which side process died.
- **Start / restart the stack:** `./deploy.sh` (it refreshes
  `TAILNET_IP` first, every time). **Re-run it** after the host's
  tailnet address changes, and after any Container Manager /
  Docker daemon restart that happened while Tailscale was down —
  that is the recovery for the residual race in SECURITY.
- **Bounce the stack remotely:** `POST /restart`. A plain container
  restart in Dockge also works once `.env` is current; the
  controller shuts children down on SIGTERM, and on the way back up
  it clears stale X locks and recovers the profile lock unattended.
- **Deploy new controller code:** push to the repo, then
  `POST /refresh_code`. Verify with `/health`: `code_source: live`
  and the new `code_sha`. No NAS visit, no image rebuild.
- **Recreate the container:** safe at any time **via deploy.sh**
  (a Dockge recreate reuses the existing `.env` — fine if the
  tailnet address hasn't changed, stale if it has). The profile
  volume is untouched by a recreate. Note a recreate also wipes
  `/app-live`, so the container comes up on the baked code until
  the next refresh.
- **Profile backup:** the whole login state is the directory
  `/volume2/PRERAK/nas-chrome/config` on the NAS. Copy it while the
  container is stopped (or accept a possibly-inconsistent copy while
  running). Restore = put the directory back and start the stack
  (via `deploy.sh`).
- **Force Chromium up/down now:** `POST /launch` / `POST /park`.
  To see it, open the noVNC page.
- **Tests:** unit tests for the discovery logic:
  `python3 -m unittest discover -s tests`. Smoke test against a
  running container (health, park, wake-on-knock, launch; add
  `--include-restart` for the restart cycle):
  `python3 tests/smoke_test.py --control-url http://<tailnet-ip>:19224 --cdp-url http://<tailnet-ip>:19222`

## SECURITY

CDP has **no authentication**: anyone who can open a connection to
port 19222 owns the browser and its logged-in profile. The control
port (19224) is unauthenticated too — it can launch/park Chromium,
restart the container, trigger a code refresh, and discloses stack
state. How the host publishes these ports is therefore the security
model.

### Chosen design: ai-bridge + deploy-time discovery + specific-IP publish

The container joins the external `ai-bridge` network (the house
pattern for the NAS stacks). Compose publishes the CDP and control
ports bound **only** to the host's tailnet address, and that address
is **discovered on the box at deploy time** by `deploy.sh`
(`tailscale` CLI, else `discover_tailnet_ip.py`) and written into
`.env` as `TAILNET_IP`. Nothing is hardcoded — the old compose
literally contained the address, which is how a stale address could
be baked into a deploy. Discovery guarantees the address existed on
the host at the moment the stack was started, and `deploy.sh`
fails closed (no start, never a wildcard fallback) when no tailnet
address exists.

**Residual risk, stated prominently:** a specific-IP publish can
still wedge if Docker re-programs the container's endpoints at a
moment when the tailnet address is not assigned — the scenario is a
Container Manager / Docker daemon restart while Tailscale is down,
with `.env` still pointing at the (currently absent) address. That
is the same failure shape as 2026-12-03. Discovery removes the
stale/hardcoded-address cause and guarantees deploy-time existence,
but it does **not** eliminate this restart-time race. The recovery
is simple and documented: bring Tailscale up, re-run `./deploy.sh`.
Two things make the residual risk smaller than the old design's:
the pre-deploy default is loopback (a Dockge Up before the first
`deploy.sh` run cannot wedge anything), and the recovery path is
one script, not a hand-diagnosis.

Also standing:

- **noVNC on 6082** is published wildcard, as before, reachable from
  LAN and tailnet. It is protected by `VNC_PASSWORD`. Set a real
  one. It worked throughout the outage precisely because wildcard
  binds don't depend on address assignment.
- **Never port-forward 19222, 19224 or 6082 on the router**, and do
  not put them behind Tailscale Funnel.
- **`CDP_ALLOW_CIDRS` is experimental and NOT reliable here.** It is
  an optional in-controller source allowlist for the CDP/control
  ports, kept from an earlier design. Under Docker published-port
  NAT, the source IP the container sees is typically the bridge
  gateway, not the real client — proven on this NAS with the Squid
  stack, where every external client presents as the bridge
  address. An allowlist keyed on the real client range would
  therefore either block everyone or no one. The specific-IP
  publish above is the real gate; do not treat the allowlist as a
  control.
- **Code refresh trust boundary.** `POST /refresh_code` makes the
  container download and run code from this repo at `CHROME_REF`.
  Anyone who can reach the control port can trigger a refresh or a
  restart — that is the same trust boundary as CDP itself
  (tailnet-bound only), and it is why the control port must never
  be exposed beyond it. A compromised repo ref would be remote
  code execution in the container: the ref is pinned by env
  (default `refs/heads/main`), the repo is Prerak's, and fetches go
  over HTTPS from GitHub. Treat push access to this repo as root
  access to this container, because it is.

### Alternatives evaluated

- **Host networking — rejected (Prerak's call).** Would have let
  the controller bind the discovered tailnet address directly, with
  no Docker publish at all. Rejected in favor of the house
  ai-bridge pattern used by every other NAS stack.
- **Wildcard CDP publish — rejected.** Tailscaled does forward
  tailnet traffic to wildcard binds (proven during the outage),
  but a wildcard CDP publish also exposes unauthenticated CDP on
  the LAN at the NAS's LAN IP. Unacceptable for a
  profile-owning protocol when a narrower option exists.
- **Loopback-only publish as the final state — rejected.** Rocky's
  connections arrive via the NAS's tailnet IP; loopback-only would
  make CDP unreachable for its actual user. Loopback is used only
  as the pre-deploy default in compose.
- **Hardcoded specific-IP publish (the old design) — superseded.**
  Same publish shape as the chosen design, but with the address
  written into the compose file by hand. The chosen design keeps
  the shape and removes the hardcoded/stale address via discovery.
  Its wedge failure (2026-12-03) is the residual risk documented
  above.
- **Tailscale inside the container / Tailscale Serve — rejected
  for v1.** Adds a second network identity, its own auth state,
  and another daemon to supervise on an Atom NAS, to solve a
  problem deploy-time discovery mostly solves.

### Standing rules

- `VNC_PASSWORD` is set on the NAS only (stack `.env`), never
  committed to this (public) repo, never sent to Rocky.
- No secrets of any kind in this repo.
- `TAILNET_IP` in `.env` is machine-written by `deploy.sh`. If it
  ever disagrees with the host's actual tailnet address, re-run
  `deploy.sh` — do not hand-edit it.
- If `ss -tlnp` on the NAS ever shows 19222/19224 bound to anything
  other than the tailnet address (or loopback, pre-deploy), treat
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
  ai-bridge networking with the tailnet address discovered at
  deploy time by `deploy.sh` (nothing hardcoded, fail-closed);
  `POST /restart` and bootstrap `refresh_code` so Rocky can bounce
  and update the stack remotely; everything in this repo, nothing
  patched in place.
