#!/bin/sh
# Name: khub - Legion Hub
# DontUseFBInk
# Legion Hub -> Kindle (Kindle side).
#
# Open the "khub" book, then turn the Kindle on its side (clockwise, so the
# old left edge is on top). Shows music + controls, app launcher and PC stats.
#
# To exit (the home screen comes back by itself):
#   - tap the X in the bottom-right corner
#   - or close LegionHub on the PC - the Kindle goes home ~30 s later
#
# Log: /mnt/us/khub.log (the Kindle's USB drive, as khub.log)

# ---- settings ---------------------------------------------------------------
VERSION=17               # shown in the log, so you can tell which copy is running
# Where the laptop can be, tried in order. 192.168.137.1 = on its own hotspot
# (LegionHub turns it on), so it works whatever network the laptop is on.
# The second is the laptop on the same Wi-Fi as the Kindle.
PC_IPS="${KDASH_PC_IPS:-192.168.137.1 192.168.1.19}"
PORT="${KDASH_PORT:-8000}"
ROT=270                    # must match ROTATE in hub.py (90 or 270)
INTERVAL=2                 # seconds between updates
FLASH_EVERY=60             # one flashing clean-up refresh every N updates (~2 min); 0 = never
OFFLINE_AFTER="${KDASH_OFFLINE_AFTER:-15}" # keep the last picture through short Wi-Fi hiccups
GIVE_UP_SECS="${KDASH_GIVE_UP_SECS:-45}"   # return home after the PC is gone this long
CLEANUP_DELAYS="${KDASH_CLEANUP_DELAYS:-2 5}"   # flashes after exit (seconds apart), to wipe traces

# ---- paths (overridable so the script can be tested off the Kindle) ----------
US="${KDASH_US:-/mnt/us}"                 # the Kindle's USB drive
FBINK="${KDASH_FBINK:-$US/libkh/bin/fbink}"
SELF="${KDASH_SELF:-$US/documents/khub.sh}"
SCREENS="${KDASH_SCREENS:-$US/khub}"      # connecting.png / offline.png
LOG="${KDASH_LOG:-$US/khub.log}"          # copy of the log on the USB drive
LIVE="${KDASH_LIVE:-/var/local/kdash}"    # runs from here, so USB can't pull it away
TMP="${KDASH_TMP:-/tmp}"
TLOG="$TMP/khub.log"
INPUT_DEVICES="${KDASH_INPUT_DEVICES:-/proc/bus/input/devices}"
INPUT_DIR="${KDASH_INPUT_DIR:-/dev/input}"
PROC="${KDASH_PROC:-/proc}"
INIT="${KDASH_INIT:-}"     # upstart | sysv | none (detected when empty)

STOP="$TMP/khub.stop"
NOW="$TMP/khub.now"        # a button was tapped: refresh straight away
PIDF="$TMP/khub.pid"
GUIF="$TMP/kdash.gui"      # records that the UI is paused (shared with older displays)
IMG="$TMP/khub.png"
BASEF="$TMP/khub.base"     # the address that answered last (read by the tap sender)
PC_IP=${PC_IPS%% *}
BASE="http://$PC_IP:$PORT"

log() {   # the log lives in memory; it's copied to the USB drive when that's there
    echo "$(date '+%H:%M:%S') $*" >> "$TLOG"
    if [ -d "$US/documents" ]; then cp -f "$TLOG" "$LOG" 2>/dev/null; fi
    return 0
}
fb()  { "$FBINK" -q "$@" >/dev/null 2>&1; }
get() {   # get URL FILE [timeout]
    if command -v wget >/dev/null 2>&1; then
        wget -q -T "${3:-5}" -O "$2" "$1" 2>/dev/null
    else
        curl -s -f -m "${3:-5}" -o "$2" "$1" 2>/dev/null
    fi
}
use_pc() {   # use_pc IP - talk to the laptop at this address from now on
    PC_IP=$1; BASE="http://$PC_IP:$PORT"
    echo "$BASE" > "$BASEF.tmp" && mv "$BASEF.tmp" "$BASEF"
}

net_state() {   # for the log: is it the Kindle's Wi-Fi, or the PC?
    s=$(lipc-get-prop com.lab126.wifid cmState 2>/dev/null)
    a=$(ifconfig wlan0 2>/dev/null | awk '/inet addr/ { sub("addr:", "", $2); print $2 }')
    if ping -c 1 -W 2 "$PC_IP" >/dev/null 2>&1; then p=ok; else p=no; fi
    q=$(iwconfig wlan0 2>/dev/null | grep -o -e 'ESSID:"[^"]*"' -e 'Signal level=[^ ]*' -e 'Power Management:[a-z]*' | tr '\n' ' ')
    echo "wifi=${s:-?} kindle_ip=${a:-none} ping_$PC_IP=$p wget_rc=${FETCH_RC:-?} ${q}"
}
PINNED=""
pin_pc_mac() {   # Keep the laptop's hardware address fixed in the Kindle's ARP table.
    # When another device joins or leaves the hotspot, the hotspot changes its
    # broadcast key; if the Kindle misses that, it can't look the laptop up
    # any more and stays "connected" while nothing gets through.
    [ "$PINNED" = "$PC_IP" ] && return 0
    mac=$(awk -v ip="$PC_IP" '$1 == ip && $4 != "00:00:00:00:00:00" { print $4 }' "$PROC/net/arp" 2>/dev/null)
    [ -n "$mac" ] || return 0
    PINNED=$PC_IP
    if ip neigh replace "$PC_IP" lladdr "$mac" dev wlan0 nud permanent 2>/dev/null || arp -s "$PC_IP" "$mac" 2>/dev/null; then
        log "pinned the laptop's address ($PC_IP = $mac)"
    else
        log "couldn't pin the laptop's address ($PC_IP = $mac)"
    fi
}
unpin_pc_mac() {   # e.g. the hotspot restarted with a new address: learn it again
    [ -n "$PINNED" ] || return 0
    ip neigh del "$PINNED" dev wlan0 2>/dev/null || arp -d "$PINNED" 2>/dev/null
    PINNED=""
}
keep_wifi_awake() {   # the Kindle turns power saving back on after every reconnect
    if iwconfig wlan0 2>/dev/null | grep -q "Power Management:on"; then
        iw dev wlan0 set power_save off 2>/dev/null || iwconfig wlan0 power off 2>/dev/null
        log "Wi-Fi power saving was back on (after a reconnect) - switched off again"
    fi
}
wifi_power_save() {   # wifi_power_save on|off - while the hub runs, the Kindle's Wi-Fi
    # power saving can make it miss the laptop hotspot's replies for many seconds
    if command -v iw >/dev/null 2>&1 && iw dev wlan0 set power_save "$1" 2>/dev/null; then
        log "Wi-Fi power saving $1 (iw)"
    elif command -v iwconfig >/dev/null 2>&1 && iwconfig wlan0 power "$1" 2>/dev/null; then
        log "Wi-Fi power saving $1 (iwconfig)"
    else
        log "couldn't switch Wi-Fi power saving $1"
    fi
}
screen() {   # screen NAME "fallback text" - a landscape picture, or plain text
    if [ -s "$SCREENS/$1.png" ] && fb -f -g file="$SCREENS/$1.png"; then
        return
    fi
    fb -c -f
    fb -m -y 18 "$2"
    fb -m -y 24 "Tap the bottom-right corner (X) to go home"
}

# ---- 1. launcher: copy to internal memory, detach, return straight away -----
# Plugging in USB hands the Kindle's drive (where this book and fbink live)
# to the PC, so the display runs from a copy in internal memory and keeps
# going while it charges. Detaching means pausing the UI (which ends the
# process that opened this book) can't take the display down with it.
prepare_live() {   # prints the folder the copies run from
    for d in "$LIVE" "$TMP/kdash-live"; do
        mkdir -p "$d/khub" 2>/dev/null || continue
        cp -f "$SELF" "$d/khub.sh" 2>/dev/null || continue
        cp -f "$SCREENS"/*.png "$d/khub/" 2>/dev/null
        if ! cmp -s "$FBINK" "$d/fbink" 2>/dev/null; then
            cp -f "$FBINK" "$d/fbink" 2>/dev/null || continue
        fi
        chmod +x "$d/fbink" 2>/dev/null
        "$d/fbink" -h >/dev/null 2>&1
        rc=$?                              # 126/127: can't run programs from here
        if [ "$rc" != 126 ] && [ "$rc" != 127 ]; then echo "$d"; return 0; fi
    done
    return 1
}
if [ "$1" != "--run" ]; then
    run="$SELF"
    if d=$(prepare_live); then
        run="$d/khub.sh"
        KDASH_FBINK="$d/fbink"; KDASH_SCREENS="$d/khub"; export KDASH_FBINK KDASH_SCREENS
    fi
    if command -v setsid >/dev/null 2>&1; then
        setsid sh "$run" --run </dev/null >/dev/null 2>&1 &
    else
        nohup sh "$run" --run </dev/null >/dev/null 2>&1 &
    fi
    exit 0
fi

: > "$TLOG"
log "v$VERSION starting (pid $$) from $0, fetching $BASE/hub.png"

# ---- 2. only one Kindle display at a time --------------------------------------
# Older copies (and the old kdash / kmusic displays) are killed with -9 so
# their exit handlers can't restart the Kindle UI underneath us; the shared
# $GUIF note means we restore the UI when we exit.
display_pids() {
    pgrep -f 'k(dash|music|hub)\.sh' 2>/dev/null \
        || ps w 2>/dev/null | awk '/k(dash|music|hub)\.sh/ && !/awk/ { print $1 }'
    # Also any older display script under another name: a shell script
    # that draws a picture fetched from the PC.
    for c in $(grep -l '\.sh' "$PROC"/[0-9]*/cmdline 2>/dev/null); do
        set -- $(tr '\0' ' ' < "$c" 2>/dev/null)
        case "$1" in sh|*/sh|ash|*/ash) ;; *) continue ;; esac
        shift
        while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do shift; done   # e.g. "sh -l file"
        [ $# -gt 0 ] && [ -f "$1" ] || continue
        grep -q 'fbink' "$1" 2>/dev/null && grep -q 'dash\.png\|np\.png\|hub\.png' "$1" 2>/dev/null \
            && { c=${c%/cmdline}; echo "${c##*/}"; }
    done
}
children_of() {   # direct child pids (e.g. an old copy's touchscreen reader)
    for s in "$PROC"/[0-9]*/stat; do
        read -r cpid _ _ ppid _ < "$s" 2>/dev/null && [ "$ppid" = "$1" ] && echo "$cpid"
    done
}
for p in $(display_pids | sort -u); do
    if [ "$p" != "$$" ] && [ "$p" != "$PPID" ]; then
        kids=$(children_of "$p")
        kill -9 "$p" 2>/dev/null && log "stopped an older display (pid $p)"
        for k in $kids; do kill -9 "$k" 2>/dev/null; done
    fi
done
echo $$ > "$PIDF"
rm -f "$STOP" "$NOW"

# ---- 3. pause / resume the Kindle interface ---------------------------------
if [ -z "$INIT" ]; then
    if [ -d /etc/upstart ]; then INIT=upstart
    elif [ -x /etc/init.d/framework ]; then INIT=sysv
    else INIT=none; fi
fi

pause_ui() {
    if [ -s "$GUIF" ]; then
        log "interface already paused"
        return
    fi
    trap '' TERM                       # stopping the UI signals its whole group
    case "$INIT" in
        upstart) stop lab126_gui >/dev/null 2>&1 ;;
        sysv)    /etc/init.d/framework stop >/dev/null 2>&1 ;;
        *)       false ;;
    esac
    rc=$?
    trap - TERM
    [ "$rc" = 0 ] && echo "$INIT" > "$GUIF"
    log "paused the Kindle interface ($INIT): rc=$rc"
}

resume_ui() {
    case "$(cat "$GUIF" 2>/dev/null)" in
        upstart) start lab126_gui >/dev/null 2>&1; log "restarted the Kindle interface: rc=$?" ;;
        sysv)    /etc/init.d/framework start >/dev/null 2>&1; log "restarted the Kindle interface: rc=$?" ;;
        *)       log "interface wasn't paused, nothing to restart" ;;
    esac
    rm -f "$GUIF"
}

# ---- 4. touch -------------------------------------------------------------------
# The PC decides what a tap hit (it drew the layout). The X corner is
# also handled here, so exiting works without the PC.
find_touch() {
    awk '
        /^I:/            { abs = 0; ev = "" }
        /^B: ABS=/       { abs = 1 }
        /^H: Handlers=/  { sub(/^H: Handlers=/, "")
                           for (i = 1; i <= NF; i++) if ($i ~ /^event[0-9]+$/) ev = $i }
        /^$/             { if (abs && ev != "" && !done) { print ev; done = 1 } }
        END              { if (abs && ev != "" && !done) print ev }
    ' "$INPUT_DEVICES" 2>/dev/null | head -n 1
}

in_x_corner() {   # the close button (bottom right of the landscape screen),
                  # in the panel's own portrait coordinates
    [ "$x" -ge 0 ] && [ "$y" -ge 0 ] || return 1
    case "$ROT" in
        270) [ "$x" -le 63 ] && [ "$y" -ge 716 ] ;;
        *)   [ "$x" -ge 536 ] && [ "$y" -le 83 ] ;;
    esac
}

touch_watch() {
    ev=$(find_touch)
    dev="$INPUT_DIR/$ev"
    if [ -z "$ev" ] || { [ ! -c "$dev" ] && [ ! -p "$dev" ]; }; then
        log "no touchscreen found - exit by closing the PC app"
        return
    fi
    log "touchscreen: $dev"
    exec 3<"$dev"
    x=-1; y=-1; down=0; t0=0; taps=0; last_ms=-1; lx=-1; ly=-1
    while [ ! -f "$STOP" ] && kill -0 "$MAIN" 2>/dev/null; do   # stop if our display is gone
        # one input_event = 16 bytes on this 32-bit Kindle = 8 x uint16
        set -- $(dd bs=16 count=1 <&3 2>/dev/null | od -An -v -t u2 2>/dev/null)
        [ $# -ge 8 ] || continue
        sec=$1; ms=$(( ($3 + $4 * 65536) / 1000 )); type=$5; code=$6; lo=$7; hi=$8
        press=""
        case "$type:$code" in
            3:0|3:53) x=$lo ;;                          # ABS_X / ABS_MT_POSITION_X
            3:1|3:54) y=$lo ;;                          # ABS_Y / ABS_MT_POSITION_Y
            3:57) if [ "$lo" = 65535 ] && [ "$hi" = 65535 ]; then press=up
                  else press=down; fi ;;                # ABS_MT_TRACKING_ID
            1:330) if [ "$lo" = 1 ]; then press=down; else press=up; fi ;;  # BTN_TOUCH
        esac
        if [ "$press" = down ] && [ "$down" = 0 ]; then
            down=1; t0=$sec
        elif [ "$press" = up ] && [ "$down" = 1 ]; then
            down=0
            held=$(( (sec - t0 + 65536) % 65536 ))
            # This touchscreen often reports one tap as two contacts ~0.1 s
            # apart; a repeat within 0.7 s and 30 px is ignored (buttons are ~58 px apart).
            now_ms=$(( sec * 1000 + ms ))
            if [ "$last_ms" -ge 0 ]; then
                gap=$(( (now_ms - last_ms + 65536000) % 65536000 ))
                dx=$(( x - lx )); dy=$(( y - ly ))
                if [ "$gap" -lt 700 ] && [ $(( dx * dx + dy * dy )) -lt 900 ]; then
                    last_ms=$now_ms
                    continue
                fi
            fi
            last_ms=$now_ms; lx=$x; ly=$y
            taps=$((taps + 1))
            [ "$taps" -le 50 ] && log "tap x=$x y=$y held=${held}s"
            if in_x_corner; then
                log "X tapped -> exit"; touch "$STOP"
            elif [ "$x" -ge 0 ] && [ "$y" -ge 0 ]; then
                r="$TMP/khub.tap.$taps"
                (
                    b=$(cat "$BASEF" 2>/dev/null); [ -n "$b" ] || b=$BASE
                    get "$b/tap?x=$x&y=$y" "$r"
                    case "$(cat "$r" 2>/dev/null)" in
                        exit*) log "PC says X -> exit"; touch "$STOP" ;;
                        ok*)   log "PC: $(cat "$r")"; touch "$NOW" ;;
                    esac
                    rm -f "$r"
                ) &
            fi
        fi
    done
}

# ---- 5. leaving: restore the Kindle -------------------------------------------
WATCH_PID=""
restored=0
restore() {
    [ "$restored" = 1 ] && return
    restored=1
    log "exiting"
    [ -n "$WATCH_PID" ] && kill "$WATCH_PID" 2>/dev/null
    lipc-set-prop com.lab126.powerd preventScreenSaver 0 2>/dev/null
    wifi_power_save on
    unpin_pc_mac
    fb -c -f
    fb -m -y 18 "Returning to the home screen..."
    resume_ui
    rm -f "$PIDF" "$STOP" "$NOW" "$IMG" "$IMG.part" "$TMP/khub.track" "$TMP"/khub.tap.*
    # The home screen redraws itself without flashing, which leaves traces;
    # a separate job flash-refreshes a few times while it comes back.
    job="for t in $CLEANUP_DELAYS; do sleep \$t; \"$FBINK\" -q -s -f >/dev/null 2>&1; done; echo \"\$(date '+%H:%M:%S') screen clean-up finished\" >> \"$TLOG\"; if [ -d \"$US/documents\" ]; then cp -f \"$TLOG\" \"$LOG\"; fi"
    if command -v setsid >/dev/null 2>&1; then
        setsid sh -c "$job" </dev/null >/dev/null 2>&1 &
    else
        nohup sh -c "$job" </dev/null >/dev/null 2>&1 &
    fi
    log "home screen restarting; screen clean-up running"
}

# ---- 6. run -----------------------------------------------------------------
BATQ=""; BAT_AT=0; BAT_SRC=""
kindle_battery() {   # sets BATQ ("bat=87&chg=1") at most every 30 s; shown on the hub
    now=$(date +%s)
    [ -n "$BAT_AT" ] && [ $((now - BAT_AT)) -lt 30 ] && [ "$BAT_AT" != 0 ] && return 0
    BAT_AT=$now
    b=$(lipc-get-prop com.lab126.powerd battLevel 2>/dev/null); src=lipc
    case "$b" in ''|*[!0-9]*)
        b=$(cat /sys/class/power_supply/*/capacity 2>/dev/null | head -n 1); src=sysfs ;;
    esac
    case "$b" in ''|*[!0-9]*) BATQ=""; return 0 ;; esac
    c=$(lipc-get-prop com.lab126.powerd isCharging 2>/dev/null)
    case "$c" in 1) ;; *) c=0 ;; esac
    BATQ="bat=$b&chg=$c"
    if [ "$src" != "$BAT_SRC" ]; then BAT_SRC=$src; log "battery $b% (read via $src)"; fi
}

fetch() {   # the address that worked last, then the others (quick tries)
    rm -f "$IMG.part"
    kindle_battery
    get "$BASE/hub.png?$BATQ" "$IMG.part"; FETCH_RC=$?
    if [ -s "$IMG.part" ]; then mv "$IMG.part" "$IMG"; return 0; fi
    sleep 1                                         # one quick retry: most misses are single
    get "$BASE/hub.png?$BATQ" "$IMG.part" 3; FETCH_RC=$?
    if [ -s "$IMG.part" ]; then mv "$IMG.part" "$IMG"; return 0; fi
    for ip in $PC_IPS; do
        [ "$ip" = "$PC_IP" ] && continue
        get "http://$ip:$PORT/hub.png?$BATQ" "$IMG.part" 2
        if [ -s "$IMG.part" ]; then
            log "PC found at $ip (was $PC_IP)"
            use_pc "$ip"; mv "$IMG.part" "$IMG"; return 0
        fi
    done
    return 1
}

lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null
wifi_power_save off
pause_ui
trap restore EXIT
trap 'touch "$STOP"' INT TERM HUP

use_pc "$PC_IP"
screen connecting "Connecting to the PC... (v$VERSION)"
MAIN=$$
touch_watch &
WATCH_PID=$!

draws=0; last=""; track=""; lost_since=""; last_flash=0; offline=0
while [ ! -f "$STOP" ]; do
    rm -f "$NOW"
    keep_wifi_awake
    if fetch; then
        pin_pc_mac
        [ -n "$lost_since" ] && log "PC is back after $(( $(date +%s) - lost_since ))s"
        lost_since=""; offline=0
        get "$BASE/track" "$TMP/khub.track"
        new_track=$(cat "$TMP/khub.track" 2>/dev/null)
        sum=$(cksum < "$IMG")
        if [ "$sum" != "$last" ]; then
            draws=$((draws + 1))
            now=$(date +%s)
            if [ "$new_track" != "$track" ] && [ $((now - last_flash)) -ge 10 ]; then
                [ -n "$track" ] && log "song changed"
                fb -f -g file="$IMG"                      # first frame / new song: clean refresh
                last_flash=$now                           # (at most one per 10 s)
            elif [ "$FLASH_EVERY" -gt 0 ] && [ $((draws % FLASH_EVERY)) -eq 0 ]; then
                fb -f -g file="$IMG"                      # periodic clean-up flash
            else
                fb -W GL16 -g file="$IMG" || fb -g file="$IMG"   # no flash
            fi
            last=$sum
            track=$new_track
        fi
    else
        now=$(date +%s)
        if [ -z "$lost_since" ]; then
            lost_since=$now
            log "PC not answering ($(net_state))"
        fi
        if [ -n "$PINNED" ] && [ $((now - lost_since)) -ge 10 ]; then
            log "unpinned the laptop's address (still no answer - it may have changed)"
            unpin_pc_mac
        fi
        if [ "$offline" = 0 ] && [ $((now - lost_since)) -ge "$OFFLINE_AFTER" ]; then
            offline=1
            log "still no answer after $((now - lost_since))s ($(net_state))"
            screen offline "Can't reach the PC ($PC_IPS)"
            last=""; track=""                              # redraw fully when it's back
        fi
        if [ $((now - lost_since)) -ge "$GIVE_UP_SECS" ]; then
            log "PC gone for ${GIVE_UP_SECS}s -> exit"
            break
        fi
    fi
    i=0
    while [ "$i" -lt "$INTERVAL" ] && [ ! -f "$STOP" ] && [ ! -f "$NOW" ]; do
        sleep 1
        i=$((i + 1))
    done
done

restore
