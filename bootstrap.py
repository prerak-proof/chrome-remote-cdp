#!/usr/bin/env python3
"""Bootstrap shim for the nas-chrome container.

Baked into the image at /app/bootstrap.py and run as the container
entrypoint. It is NOT a supervisor: on every start it decides which
controller.py to run, then os.execve()s it -- the controller replaces
this process and is PID 1. The bootstrap does not stay resident.

Code locations:
  - baked copy:  /app/controller.py       (from the image build)
  - live copy:   /app-live/controller.py  (container writable layer,
                                           fetched by a refresh)

Start logic:
  1. If the refresh marker /app-live/refresh-requested exists (left
     by POST /refresh_code, or by an operator), download the repo
     archive zip for CHROME_REF (default refs/heads/main; the repo
     is public, no token), extract every top-level .py file into
     /app-live/, and verify each with py_compile. On success, record
     the ref and the commit sha (best-effort, from the GitHub API)
     in /app-live/code-info.json and exec the live copy.
     On any failure: log loudly, fall back to the last live copy if
     one exists and compiles, else the baked copy. The marker is
     deleted either way, so a bad ref cannot loop forever.
  2. With no marker: exec the live copy if one exists and compiles,
     else the baked copy.

Environment knobs:
  CHROME_REF          repo ref to fetch (default refs/heads/main)
  CHROME_REPO         owner/repo (default prerak-proof/chrome-remote-cdp)
  CHROME_ARCHIVE_URL  exact archive URL to fetch instead of the
                      constructed GitHub one (test/ops knob; file://
                      URLs work, which is how the local fixture test
                      exercises this code without the real repo)
  CHROME_COMMITS_URL  exact commits API URL for the sha lookup
  APP_DIR             baked code dir (default /app)
  APP_LIVE_DIR        live code dir (default /app-live)

Python 3 standard library only.
"""

import io
import json
import os
import py_compile
import sys
import tempfile
import time
import urllib.request
import zipfile

APP_DIR = os.environ.get("APP_DIR", "/app")
LIVE_DIR = os.environ.get("APP_LIVE_DIR", "/app-live")
BAKED = os.path.join(APP_DIR, "controller.py")
LIVE = os.path.join(LIVE_DIR, "controller.py")
MARKER = os.path.join(LIVE_DIR, "refresh-requested")
INFO = os.path.join(LIVE_DIR, "code-info.json")
REF = os.environ.get("CHROME_REF", "refs/heads/main")
REPO = os.environ.get("CHROME_REPO", "prerak-proof/chrome-remote-cdp")


def log(msg):
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{ts} bootstrap: {msg}", flush=True)


def archive_url():
    override = os.environ.get("CHROME_ARCHIVE_URL", "").strip()
    if override:
        return override
    return f"https://github.com/{REPO}/archive/{REF}.zip"


def ref_short():
    for prefix in ("refs/heads/", "refs/tags/"):
        if REF.startswith(prefix):
            return REF[len(prefix):]
    return REF


def fetch_sha():
    """Best-effort commit sha for the configured ref; None on failure."""
    url = os.environ.get("CHROME_COMMITS_URL", "").strip() or \
        f"https://api.github.com/repos/{REPO}/commits/{ref_short()}"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "nas-chrome-bootstrap",
                          "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        return data.get("sha")
    except Exception as exc:
        log(f"sha lookup failed (best-effort, continuing): {exc}")
        return None


def compiles(path):
    try:
        fd, cfile = tempfile.mkstemp(suffix=".pyc")
        os.close(fd)
        try:
            py_compile.compile(path, cfile=cfile, doraise=True)
            return True
        finally:
            os.unlink(cfile)
    except Exception as exc:
        log(f"py_compile failed for {path}: {exc}")
        return False


def do_refresh():
    """Fetch + extract + verify. Returns True on success."""
    url = archive_url()
    log(f"refresh marker present; fetching {url}")
    with urllib.request.urlopen(url, timeout=120) as resp:
        payload = resp.read()
    log(f"downloaded {len(payload)} bytes")
    extracted = []
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for name in zf.namelist():
            parts = name.split("/")
            # Top-level .py files only: <archive-root>/<file>.py
            if len(parts) == 2 and parts[1].endswith(".py") and parts[1]:
                data = zf.read(name)
                dest = os.path.join(LIVE_DIR, parts[1])
                with open(dest, "wb") as fh:
                    fh.write(data)
                extracted.append(dest)
                log(f"extracted {name} -> {dest} ({len(data)} bytes)")
    if LIVE not in extracted:
        log("ERROR: archive did not contain a top-level controller.py")
        return False
    for path in extracted:
        if not compiles(path):
            log(f"ERROR: extracted {path} does not compile")
            return False
    info = {
        "source": "live",
        "ref": REF,
        "sha": fetch_sha(),
        "archive_url": url,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(INFO, "w") as fh:
        json.dump(info, fh, indent=2)
    log(f"refresh OK: ref={REF} sha={info['sha']}")
    return True


def read_info():
    try:
        with open(INFO) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def main():
    os.makedirs(LIVE_DIR, exist_ok=True)
    source = None
    info = {}

    if os.path.exists(MARKER):
        try:
            if do_refresh():
                source = "live"
                info = read_info()
        except Exception as exc:
            log(f"ERROR: refresh failed: {exc!r}")
        finally:
            try:
                os.unlink(MARKER)
                log("refresh marker deleted")
            except OSError:
                pass
        if source is None:
            if os.path.exists(LIVE) and compiles(LIVE):
                log("falling back to the last live copy")
                source = "live"
                info = read_info()
            else:
                log("falling back to the baked copy")
                source = "baked"
    elif os.path.exists(LIVE) and compiles(LIVE):
        source = "live"
        info = read_info()
    else:
        source = "baked"

    target = LIVE if source == "live" else BAKED
    env = dict(os.environ)
    env["CHROME_CODE_SOURCE"] = source
    if source == "live":
        env["CHROME_CODE_REF"] = info.get("ref") or REF
        env["CHROME_CODE_SHA"] = info.get("sha") or "unknown"
    else:
        env["CHROME_CODE_REF"] = "baked"
        env["CHROME_CODE_SHA"] = "baked"
    log(f"exec controller: {target} (source={source}, "
        f"ref={env['CHROME_CODE_REF']}, sha={env['CHROME_CODE_SHA']})")
    os.execve(sys.executable, [sys.executable, target], env)


if __name__ == "__main__":
    main()
