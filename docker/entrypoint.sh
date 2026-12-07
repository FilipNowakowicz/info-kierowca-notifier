#!/bin/bash
# Runs the notifier, a virtual screen for the login browser, and a private
# browser-based viewer of that screen. See docs/DOCKER.md.
set -euo pipefail
umask 077

config_dir=$HOME/.config/info-kierowca-notifier
state_dir=$HOME/.local/state/info-kierowca-notifier

# One notifier per volume. The descriptors stay open for the life of this
# script, so the locks are released when the container stops.
exec 8>"$state_dir/.instance.lock" 9>"$config_dir/.instance.lock"
if ! flock -n 8 || ! flock -n 9; then
    echo "Another notifier already uses this configuration or state volume." >&2
    exit 1
fi

# A hard stop (power loss, OOM, docker kill) skips cleanup() below and leaves
# lock files naming PIDs, which are soon reused in a new container. Xvfb would
# refuse to start, and the app could take a dead login for a live one. The lock
# above means nothing else is running, so all of them are stale.
work=/tmp/notifier
rm -rf -- "$work" /tmp/.X99-lock /tmp/.X11-unix/X99 \
    "$state_dir/auto-refresh.lock" "$state_dir"/chrome-*-profile/Singleton*
mkdir "$work"

# The viewer shows a browser that may be logged in, so it gets a password
# even though it is only published on the host's loopback interface.
vnc_password_file=$config_dir/vnc-password
if [[ ! -s $vnc_password_file ]]; then
    head -c 6 /dev/urandom | base64 | tr '+/' '-_' >"$vnc_password_file"
fi

cleanup() {
    trap '' TERM INT
    # Includes the login helper and Chromium, which the app starts detached.
    # Everything here runs as one user in the container's own PID namespace.
    kill -TERM -1 2>/dev/null || true
    for ((i = 0; i < 80; i++)); do
        kill -0 -1 2>/dev/null || break
        sleep 0.1
    done
    # Exiting is what lets the restart policy recover, so never wait longer.
    kill -KILL -1 2>/dev/null || true
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

export DISPLAY=:99 XAUTHORITY=$work/Xauthority
xauth -q -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"
Xvfb "$DISPLAY" -screen 0 1024x900x24 -nolisten tcp -auth "$XAUTHORITY" &
display_pid=$!
for ((i = 0; i < 50; i++)); do
    xdpyinfo >/dev/null 2>&1 && break
    sleep 0.1
done
xdpyinfo >/dev/null

openbox --startup /bin/true &
wm_pid=$!
x11vnc -display "$DISPLAY" -localhost -rfbport 5900 -passwdfile "$vnc_password_file" \
    -forever -shared -quiet &
vnc_pid=$!
websockify --web /usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 &
viewer_pid=$!
python -m info_kierowca_notifier &
app_pid=$!

# If any part stops, stop the container and let the restart policy recover.
wait -n "$display_pid" "$wm_pid" "$vnc_pid" "$viewer_pid" "$app_pid"
