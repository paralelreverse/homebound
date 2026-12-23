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
        xdotool search --name '^Mobile Link$' > /dev/null 2>&1 && { sleep 4; return; }
        sleep 1
    done
    echo "The window did not open:"; cat "$OUT/gui.log"; exit 1
}
shot() { import -window root "$OUT/$1.png"; }
stop() { gapplication action $APP quit; sleep 3; }

accepted() { grep -q '"alpha_accepted": true' "$CONFIG"; }
fail() { shot failed; echo "$1"; cat "$OUT/gui.log"; exit 1; }

# 1. first start: declining the alpha notice closes the app
start; shot 1-first-start
xdotool key Escape; sleep 4
accepted && fail "declining the notice counted as accepting it"
flatpak ps --columns=application | grep -q $APP && fail "the app kept running after the notice was declined"

# 2. accepting it with a click.  The window is always in the same place on this screen; if the notice's
#    text changes, see failed.png for where the button is now.
start; accepted && fail "the notice was accepted without a click"
xdotool mousemove 500 515 click 1; sleep 3
accepted || fail "clicking 'I Understand and Accept' did nothing"
stop

# 3. the main window with a drive whose name isn't valid markup, then the pairing code
mkdir -p "$HOME/R&D drive"
flatpak run $APP add-location "$HOME/R&D drive"
start; shot 2-main-window
gapplication action $APP pair; sleep 4; shot 3-pairing
stop

if grep -E 'Traceback|Gtk-CRITICAL|Adwaita-CRITICAL|GLib-GObject-CRITICAL|from markup|refresh failed' "$OUT/gui.log"; then
    cat "$OUT/gui.log"; exit 1
fi
echo "GUI smoke test passed"
