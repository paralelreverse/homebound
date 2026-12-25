#!/bin/bash
# Starts the desktop app on a virtual screen, checks that its windows open and that the phone pages work
# with a stand-in phone, and saves screenshots.
#   dbus-run-session -- xvfb-run -a -s "-screen 0 1000x860x24" linux/tests/gui_smoke.sh <output folder>
# It tests the installed Flatpak. With HOMEBOUND_SOURCE=1 it runs the code in this folder instead.
set -euo pipefail
APP=io.github.homebound.Homebound
OUT=$(realpath "$1")
TESTS=$(realpath "$(dirname "$0")")
export GSK_RENDERER=cairo
if [ -n "${HOMEBOUND_SOURCE:-}" ]; then
    CONFIG=$HOME/.config/homebound/config.json
    DB=$HOME/.local/share/homebound/homebound.sqlite3
    app() { (cd "$TESTS/.." && exec python3 -m homebound "$@"); }
else
    CONFIG=$HOME/.var/app/$APP/config/homebound/config.json
    DB=$HOME/.var/app/$APP/data/homebound/homebound.sqlite3
    app() { flatpak run --env=GSK_RENDERER=cairo --env=GDK_DEBUG="${GDK_DEBUG:-}" \
        --env=HOMEBOUND_BACKUP_PASSWORD="${HOMEBOUND_BACKUP_PASSWORD:-}" $APP "$@"; }
fi

openbox & WM=$!
trap 'gapplication action $APP quit 2>/dev/null || true; kill $WM ${PHONE:-} 2>/dev/null || true' EXIT

start() {
    app >> "$OUT/gui.log" 2>&1 &
    for _ in $(seq 60); do
        xdotool search --name '^Proto-link$' > /dev/null 2>&1 && { sleep 4; return; }
        sleep 1
    done
    echo "The window did not open:"; cat "$OUT/gui.log"; exit 1
}
shot() { import -window root "$OUT/$1.png"; }
stop() { gapplication action $APP quit; sleep 3; }
click() { xdotool mousemove "$1" "$2" click 1; sleep "${3:-1}"; }
page() { gapplication action $APP page "'$1'"; sleep 2; }
running() { gdbus call --session -d org.freedesktop.DBus -o / -m org.freedesktop.DBus.NameHasOwner $APP | grep -q true; }

accepted() { grep -q '"alpha_accepted": true' "$CONFIG"; }
fail() { shot failed; echo "FAILED: $1"; cat "$OUT/gui.log"; exit 1; }
asked() { for _ in $(seq 10); do sleep 1; grep -q "$1" "$OUT/asked.txt" && return; done; { cat "$OUT/asked.txt"; fail "the phone was not asked: $1"; }; }

# 1. first start: declining the alpha notice closes the app
start; shot 1-first-start
xdotool key Escape; sleep 4
accepted && fail "declining the notice counted as accepting it"
running && fail "the app kept running after the notice was declined"

# 2. accepting it with a click.  The window is always in the same place on this screen; if the notice's
#    text changes, see failed.png for where the button is now.
start; accepted && fail "the notice was accepted without a click"
click 500 515 3
accepted || fail "clicking 'I Understand and Accept' did nothing"
stop

# 3. the main window with a drive whose name isn't valid markup, then the pairing code
mkdir -p "$HOME/R&D drive"
app add-location "$HOME/R&D drive"
export GDK_DEBUG=no-portals   # this machine has no desktop service for file dialogs: use GTK's own one
start; unset GDK_DEBUG; page storage; shot 2-storage
gapplication action $APP pair; sleep 4; shot 3-pairing
xdotool key Escape; sleep 1

# 4. a phone connects; its pages show what it reports
python3 "$TESTS/fake_phone.py" "$(app pair | grep '^homebound://')" "$OUT/asked.txt" > "$OUT/phone.log" 2>&1 & PHONE=$!
for _ in $(seq 20); do grep -q connected "$OUT/phone.log" && break; sleep 1; done
grep -q connected "$OUT/phone.log" || { cat "$OUT/phone.log"; fail "the stand-in phone could not connect"; }
sleep 3
page overview; shot 4-overview
gdbus call --session -d $APP -o /io/github/homebound/Devices -m io.github.homebound.Devices.List | tee "$OUT/devices.txt"
grep -q 'Galaxy Buds2 Pro.*"battery": 55' "$OUT/devices.txt" || fail "the desktop does not get the phone's devices"
page messages; asked '"sms.threads"'; click 330 215 2; asked '"sms.messages"'; shot 5-messages
xdotool type --delay 40 "On my way"; xdotool key Return; asked '"text": "On my way"'; shot 5a-sending
sleep 4; shot 5b-not-sent
click 913 712 4  # "Try Again"
shot 5c-sent; [ "$(grep -c '"text": "On my way"' "$OUT/asked.txt")" = 2 ] || fail "Try Again did not send the text again"
# a group: nothing can be typed; "Write to One..." opens the conversation with the first of them
click 370 322 2; asked '"thread": 4'; shot 5d-group
n=$(grep -c '"sms.send"' "$OUT/asked.txt"); xdotool type --delay 40 "to all"; xdotool key Return; sleep 2
[ "$(grep -c '"sms.send"' "$OUT/asked.txt")" = "$n" ] || fail "a text was sent from a group"
click 893 760 2; shot 5e-group-members; xdotool key Escape; sleep 1
# a text that was typed stays with its conversation: it must not go to the next person
click 330 215 2; xdotool type --delay 40 "only for Ana"
click 330 268 2; asked '"thread": 2'; xdotool key Return; sleep 2; shot 5f-other-person
grep -q "only for Ana" "$OUT/asked.txt" && fail "a text typed for one person was sent to another"
click 330 215 2; shot 5g-draft-kept; xdotool key Return; asked '"number": "+15550101", "text": "only for Ana"'
# pictures: small in the conversation, larger with a click, saved from there; then the saved one is sent, and again after it failed
click 330 375 3; asked '"picture": "14"'; asked '"picture": "gone"'; shot 5h-pictures
click 620 300 2; asked '"size": 1600'; shot 5i-picture; xdotool key Tab; sleep 0.3; xdotool key Return; sleep 2; shot 5j-picture-saved
saved=$(find "$HOME" -name 'Picture 20*.png' 2>/dev/null | head -1); [ -n "$saved" ] || fail "the picture was not saved"
xdotool key Escape; sleep 1; click 330 215 2; shot 5k-picture-closed; click 518 766 3; shot 5k-choose-picture
# GTK's dialog first only shows the folder: click the picture, then "Open"
xdotool type --delay 40 "$saved"; sleep 1; xdotool key Return; sleep 2; shot 5k-file-found
click 430 337 1; click 864 600 2; shot 5l-picture-chosen
xdotool type --delay 40 "Look"; xdotool key Return; asked '"text": "Look"'; sleep 4; shot 5m-picture-not-sent
click 913 712 4; shot 5n-picture-sent; [ "$(grep -c '"mms.send"' "$OUT/asked.txt")" = 2 ] || fail "Try Again did not send the picture again"
grep -q "didn't arrive" "$OUT/gui.log" && fail "the phone got a damaged picture"
page notifications; shot 6-notifications
page files; asked '"path": ""'; click 560 230 2; asked '"path": "primary"'; shot 7-files
page phones; shot 8-phones
# look through the backup: find the deleted photo, save a copy on the PC, and put it back on the phone
gapplication action $APP backup; sleep 2; shot 14-backup
xdotool type --delay 40 "camera"; sleep 2; shot 14a-search
xdotool key ctrl+a; xdotool type --delay 40 "party"; sleep 2; shot 14b-deleted
xdotool key Tab; sleep 0.3; xdotool key Tab; sleep 0.3; xdotool key Return; sleep 1; shot 14c-saved
xdotool key Tab; sleep 0.3; xdotool key Return; sleep 3; shot 14d-put-back
asked '"folder": "primary/DCIM/Camera"'; grep -q 'R&D <party>.jpg' "$OUT/asked.txt" || fail "the wrong file was put back"
find "$HOME" -name 'R&D *party*' -not -path "$HOME/R&D drive/*" 2>/dev/null | tee "$OUT/saved.txt"
grep -q . "$OUT/saved.txt" || fail "no copy was saved on the PC"
xdotool key Escape; sleep 1; shot 14e-search-cleared; xdotool key Escape; sleep 1; shot 14f-closed
page storage; xdotool mousemove 600 500 click --repeat 20 --delay 30 5; sleep 1; shot 11-backup-check
click 817 743 3  # "Check Now"
python3 -c 'import sqlite3, sys; sys.exit(not sqlite3.connect(sys.argv[1]).execute("SELECT 1 FROM events WHERE message LIKE ?", ("Backup check finished%",)).fetchone())' "$DB" \
    || fail "\"Check Now\" did nothing"
# encryption: a password typed differently the second time isn't accepted; then nothing stays readable on the drive
click 817 399 2; shot 11a-encrypt
xdotool type --delay 40 "drei gelbe Fische"; xdotool key Return; sleep 0.5; xdotool type --delay 40 "drei gelbe Fiscye"; xdotool key Return
sleep 1; shot 11b-different; grep -q '"encrypt": true' "$CONFIG" && fail "two different passwords were accepted"
xdotool key BackSpace BackSpace; xdotool type --delay 40 "he"; xdotool key Return; sleep 5; shot 11c-encrypted
grep -q '"encrypt": true' "$CONFIG" || fail "encryption was not turned on"
find "$HOME/R&D drive" -type f | tee "$OUT/drive.txt"
grep -v -e '\.protolink$' -e 'READ ME.txt$' -e '/\.homebound-' "$OUT/drive.txt" && fail "there are readable files on the drive"
grep -c '\.protolink$' "$OUT/drive.txt" || fail "there are no encrypted files on the drive"
app encryption | tee "$OUT/encryption.txt"; grep -q "are encrypted" "$OUT/encryption.txt" || fail "not everything is encrypted"
# ... and the drive and the password are enough to get it back, on the command line and in the app
HOMEBOUND_BACKUP_PASSWORD="drei gelbe Fische" app decrypt "$HOME/R&D drive" "$HOME/restored" || fail "decrypting failed"
grep -rq "content of primary" "$HOME/restored" || fail "the files that came back are wrong"
click 830 454 2; shot 11d-open
# the same phone is paired again: still one phone, and the window with the code closes
page phones; gapplication action $APP pair; sleep 4
python3 "$TESTS/fake_phone.py" "$(app pair | grep '^homebound://')" "$OUT/asked.txt" > "$OUT/phone2.log" 2>&1 &
for _ in $(seq 20); do grep -q connected "$OUT/phone2.log" && break; sleep 1; done; sleep 2; shot 8b-paired-again
[ "$(python3 -c 'import sqlite3, sys; print(*sqlite3.connect(sys.argv[1]).execute("SELECT COUNT(*) FROM devices").fetchone())' "$DB")" = 1 ] \
    || { cat "$OUT/phone2.log"; fail "a phone that was paired again counts as a new one"; }
xdotool search --name '^Proto-link$' windowsize --sync 400 700; sleep 2; shot 9-narrow
page messages; shot 10-narrow-messages
stop

# 5. the phone stopped backing up nine days ago, and the user was told before the restart; a new version is out
app status > "$OUT/status.txt"; grep -q "Needs attention" "$OUT/status.txt" && fail "warnings although all is well"
python3 - "$DB" <<'END'
import json, sqlite3, sys, time
db, old = sqlite3.connect(sys.argv[1]), time.time() - 9 * 86400
db.execute("UPDATE devices SET paired_at=1, last_backup_ok=?", (old,))
ids = [r[0] for r in db.execute("SELECT id FROM devices")]
db.execute("INSERT OR REPLACE INTO meta VALUES ('alerts', ?)",
           (json.dumps({f"phone:{i}": {"since": old, "told": time.time(), "alert": {}} for i in ids}),))
# ... and a newer version is known; GitHub was asked just now, so the app doesn't do it
db.execute("INSERT OR REPLACE INTO meta VALUES ('updates', ?)",
           (json.dumps({"newest": "99.1.0", "checked": time.time(), "told": "99.1.0"}),))
db.commit()
END
start; sleep 5; page storage; shot 12-warning-banner; page phones; sleep 1; shot 13-warning
app status > "$OUT/status.txt"
grep -q "for 9 days" "$OUT/status.txt" || { cat "$OUT/status.txt"; fail "no warning about a phone that stopped backing up"; }
grep -q "Proto-link 99.1.0 is out" "$OUT/status.txt" || { cat "$OUT/status.txt"; fail "a new version isn't mentioned"; }
# this machine has neither a browser nor the desktop service that opens links: the banner must stay
gapplication action $APP new-version; sleep 2; shot 15-no-browser
python3 -c 'import json, sqlite3, sys; v = json.loads(sqlite3.connect(sys.argv[1]).execute("SELECT value FROM meta WHERE key=?", ("updates",)).fetchone()[0]); sys.exit("seen" in v or v["newest"] != "99.1.0")' "$DB" \
    || fail "the banner went away although no page was opened"
stop

# The exceptions are missing services of the test machine, not of the app. Without the service that opens links,
# GTK 4.22 also trips over its own error message (gtk_openuri_portal..., g_task_return_error, GTask gtk_uri_launcher_launch).
if grep -E 'Traceback|Gtk-CRITICAL|Adwaita-CRITICAL|GLib-GObject-CRITICAL|Gtk-WARNING|Adwaita-WARNING|from markup|refresh failed' "$OUT/gui.log" \
        | grep -vE 'accessibility bus|portal monitor|OpenURI portal|gtk_openuri_portal_open_uri_finish|g_task_return_error: assertion|GTask gtk_uri_launcher_launch'; then
    cat "$OUT/gui.log"; exit 1
fi
echo "GUI smoke test passed"
