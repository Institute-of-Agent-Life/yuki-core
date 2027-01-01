#!/bin/sh
set -eu

RUNTIME_DIR="/usr/local/lib/yuki-snowluma"

# The upstream setup starts a web viewer unconditionally. Desktop talks to x11vnc.
if [ -f /opt/noVNC/utils/novnc_proxy ]; then
  ln -sf /bin/true /opt/noVNC/utils/novnc_proxy
fi

# Intercept `qq` ahead of /usr/bin/qq -> /opt/QQ/qq with the Linux child-subreaper wrapper.
# Electron's app.relaunch() execs /proc/self/exe (/opt/QQ/qq) directly, so it never recurses.
if [ -x "${RUNTIME_DIR}/qq_supervise.py" ]; then
  ln -sf "${RUNTIME_DIR}/qq_supervise.py" /usr/local/bin/qq
fi

mkdir -p /etc/supervisor/conf.d
cat > /etc/supervisor/conf.d/yuki-lifecycle.conf <<'EOF'
[program:yuki-lifecycle]
command=/usr/bin/python3 /usr/local/lib/yuki-snowluma/lifecycle_watchdog.py
directory=/app
user=root
priority=30
autostart=true
autorestart=true
startsecs=2
stopwaitsecs=8
stdout_logfile=/dev/stdout
stdout_logfile_maxbytes=0
stderr_logfile=/dev/stderr
stderr_logfile_maxbytes=0
EOF

exec /root/start.sh
