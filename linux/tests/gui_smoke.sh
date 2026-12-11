#!/bin/bash
# Starts the installed Flatpak on a virtual screen, checks that its windows open, and saves screenshots.
#   dbus-run-session -- xvfb-run -a -s "-screen 0 1000x860x24" linux/tests/gui_smoke.sh <output folder>
set -euo pipefail
APP=io.github.homebound.Homebound
OUT=$(realpath "$1")
CONFIG=$HOME/.var/app/$APP/config/homebound/config.json
export GSK_RENDERER=cairo

openbox & WM=$!
trap 'flatpak kill $APP 2>/dev/null || true; kill $WM 2>/dev/null || true' EXIT

start() {
    flatpak run --env=GSK_RENDERER=cairo $APP >> "$OUT/gui.log" 2>&1 &
    for _ in $(seq 60); do
        xdotool search --name '^Homebound$' > /dev/null 2>&1 && { sleep 4; return; }
        sleep 1
    done
    echo "The window did not open:"; cat "$OUT/gui.log"; exit 1
}
shot() { import -window root "$OUT/$1.png"; }
stop() { gapplication action $APP quit; sleep 3; }

# 1. first start: the alpha notice
start; shot 1-first-start; stop
grep -q '"alpha_accepted": false' "$CONFIG" || { echo "the notice was accepted without a click"; exit 1; }

# 2. after accepting: the main window, then the pairing code
sed -i 's/"alpha_accepted": false/"alpha_accepted": true/' "$CONFIG"
start; shot 2-main-window
gapplication action $APP pair; sleep 4; shot 3-pairing
stop

if grep -E 'Traceback|Gtk-CRITICAL|Adwaita-CRITICAL|GLib-GObject-CRITICAL' "$OUT/gui.log"; then
    cat "$OUT/gui.log"; exit 1
fi
echo "GUI smoke test passed"
