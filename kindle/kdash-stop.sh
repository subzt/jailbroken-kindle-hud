#!/bin/sh
# Emergency stop for the Kindle display (khub.sh, and the older kdash.sh /
# kmusic.sh). Run from kTerm or SSH. Normally you just tap the X; this is for
# when something's stuck.

TMP="${KDASH_TMP:-/tmp}"
FBINK="${KDASH_FBINK:-/mnt/us/libkh/bin/fbink}"

# Ask them to exit cleanly, give them a few seconds.
touch "$TMP/khub.stop" "$TMP/kdash.stop" "$TMP/kmusic.stop"
i=0
while [ "$i" -lt 6 ] && { [ -f "$TMP/khub.pid" ] || [ -f "$TMP/kdash.pid" ] || [ -f "$TMP/kmusic.pid" ]; }; do
    sleep 1
    i=$((i + 1))
done

# Anything still running (including older versions) gets killed.
for p in $(pgrep -f 'k(dash|music|hub)\.sh' 2>/dev/null \
           || ps w 2>/dev/null | awk '/k(dash|music|hub)\.sh/ && !/awk/ { print $1 }'); do
    [ "$p" != "$$" ] && kill -9 "$p" 2>/dev/null
done

# Bring the Kindle interface back if it's still paused.
case "$(cat "$TMP/kdash.gui" 2>/dev/null)" in
    upstart) start lab126_gui >/dev/null 2>&1 ;;
    sysv)    /etc/init.d/framework start >/dev/null 2>&1 ;;
esac
rm -f "$TMP/kdash.gui" "$TMP/khub.pid" "$TMP/khub.stop" "$TMP/khub.now" \
      "$TMP/kdash.pid" "$TMP/kdash.stop" "$TMP/kmusic.pid" "$TMP/kmusic.stop" "$TMP/kmusic.now"
lipc-set-prop com.lab126.powerd preventScreenSaver 0 2>/dev/null
"$FBINK" -q -c -f >/dev/null 2>&1
