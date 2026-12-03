FROM debian:bookworm-slim

# The classic, boring stack: Xvfb (fake screen) + Chromium on it +
# x11vnc (VNC server) + noVNC/websockify (VNC in a web page).
# Same shape as the Amazon MCP browser variant. Nothing streams,
# nothing adapts, nothing needs ptrace or Wayland.
#
# Process model: the image entrypoint is a tiny bootstrap shim
# (/app/bootstrap.py, Python 3 standard library only) that decides
# which controller to run -- the baked copy at /app/controller.py or
# a live copy fetched into /app-live/ after POST /refresh_code --
# and then os.execve()s it. The bootstrap does not stay resident:
# the CONTROLLER is PID 1. It supervises every program below, owns
# the CDP proxy and the control/health port, and owns Chromium's
# park/wake lifecycle. There is no shell entrypoint and no init
# wrapper -- if the controller dies, the container dies and Docker's
# restart policy is the watchdog.
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium \
      xvfb \
      x11vnc \
      novnc \
      websockify \
      openbox \
      xterm \
      python3 \
      iproute2 \
      procps \
      ca-certificates \
      fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY controller.py /app/controller.py
COPY bootstrap.py /app/bootstrap.py
COPY discover_tailnet_ip.py /app/discover_tailnet_ip.py
RUN mkdir -p /app-live

ENV PYTHONUNBUFFERED=1

# Container ports (see docker-compose.yaml for how they are
# published on the host): 6080 = noVNC web page, 9222 = CDP proxy,
# 9224 = control/health. (9223, Chromium's real CDP port, and 5900,
# VNC, are container-internal and never published.)
EXPOSE 6080 9222 9224
ENTRYPOINT ["python3", "/app/bootstrap.py"]
