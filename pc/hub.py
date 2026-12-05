#!/usr/bin/env python3
"""
Legion Hub -> Kindle (PC side).  One landscape screen with:
  - now playing + play/pause/prev/next/volume buttons   (top left)
  - launcher tiles: Claude, File Explorer, Zen Browser   (bottom left)
  - FPS (only in a game), GPU, CPU and memory            (right column)

Run LegionHub.exe (or `python hub.py`). It asks for Administrator once (needed
for CPU temp/fan and FPS), starts three small helpers (nvidia-smi, a PowerShell
sensor reader, PresentMon), and serves one picture that the Kindle shows.
Closing the window stops every helper.

Endpoints   /hub.png            the picture the Kindle shows (portrait file,
                                content turned sideways - see ROTATE)
            /track              short id of the current song (clean refresh)
            /tap?x=&y=          a touch in the Kindle's own coordinates
            /health             "ok"
            /debug              everything the app currently sees, as JSON
            /quit               stops the app (only accepted from this PC)
Option      --no-elevate        skip the admin prompt (CPU temp/fan, FPS blank)
"""

import asyncio
import atexit
import base64
import ctypes
import hashlib
import io
import math
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import psutil
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

# ---------------------------------------------------------------- settings
PORT     = int(os.environ.get("HUB_PORT", 8000))
ROTATE   = 270            # 90 = Kindle turned clockwise (landscape); 270 = the other way; 0 = portrait layout not supported
SAMPLE_S = 2.0            # seconds per sample (also the CPU-usage window); the Kindle asks every 2 s
IDLE_AFTER_S = 30         # no picture asked for this long -> sensors and drawing stop (light 24/7)
MIN_FPS  = 15             # below this it's a background app, not a game
STICKY_S = 20             # keep showing a paused song this long
EXPECTED_IP = "192.168.1.19"
# The laptop hosts its own Windows Mobile Hotspot for the Kindle, so the hub
# works on any network (college LAN, phone tether, nothing...). On its own
# hotspot Windows is always 192.168.137.1. Keeps the hotspot's name/password.
HOTSPOT     = True
HOTSPOT_IP  = "192.168.137.1"
HOTSPOT_EVERY_S = 15      # how often to check the hotspot is still on

# Weather bar (Open-Meteo: free, no key). WEATHER_PLACE "" = work out where
# this PC is from its internet address (once a day); or "lat,lon,Name",
# e.g. "51.51,-0.13,London".
WEATHER_PLACE   = ""
WEATHER_EVERY_S = 15 * 60   # how often to fetch a new forecast

# Apps that draw frames but are never "the game".
FPS_IGNORE = {
    "dwm.exe", "explorer.exe", "searchhost.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "textinputhost.exe",
    "applicationframehost.exe", "legionhub.exe", "<unknown>",
    # browsers and everyday apps draw frames for video / animations too
    "zen.exe", "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
    "vivaldi.exe", "msedgewebview2.exe", "claude.exe", "discord.exe", "spotify.exe",
    "code.exe", "slack.exe", "ms-teams.exe", "teams.exe", "whatsapp.exe", "vlc.exe",
    "applemusic.exe", "obs64.exe", "steamwebhelper.exe", "nvidia overlay.exe",
    "legionspace.exe", "lenovolegionzone.exe", "powertoys.exe", "windowsterminal.exe",
}
# Friendlier names for the app that's playing (matched in its app id).
APP_NAMES = {
    "spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge",
    "firefox": "Firefox", "opera": "Opera", "brave": "Brave",
    "applemusic": "Apple Music", "itunes": "iTunes", "zunemusic": "Media Player",
    "microsoft.media.player": "Media Player", "vlc": "VLC",
    "foobar2000": "foobar2000", "musicbee": "MusicBee", "aimp": "AIMP",
    "tidal": "TIDAL", "deezer": "Deezer", "amazon": "Amazon Music",
    "youtube": "YouTube Music", "discord": "Discord", "winamp": "Winamp",
}

ELEVATE = "--no-elevate" not in sys.argv
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(sys.executable)
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "tools")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


LOG_FILE = os.path.join(HERE, "hub.log")
_log_lock = threading.Lock()


def log(*a):
    """Print, and keep a copy in hub.log next to the exe (restarted each run,
    capped at ~1 MB) so problems can be looked at afterwards."""
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    with _log_lock:
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1_000_000:
                os.replace(LOG_FILE, LOG_FILE + ".old")
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------- helpers we own
_children = []                       # Popen objects; all killed on exit
_children_lock = threading.Lock()
_stopping = False


def spawn(args, **kw):
    """Start a helper process that is killed when this app exits."""
    p = subprocess.Popen(args, creationflags=NO_WINDOW, **kw)
    with _children_lock:
        _children[:] = [c for c in _children if c.poll() is None]
        _children.append(p)
    return p


class Backoff:
    """Restart delay for a helper: short if it ran a while, growing (up to
    2 min) if it keeps dying straight away - e.g. PresentMon without admin."""
    def __init__(self):
        self.delay = 5

    def wait(self, ran_for):
        self.delay = 5 if ran_for > 30 else min(self.delay * 2, 120)
        end = time.time() + self.delay
        while time.time() < end and not _stopping:
            time.sleep(0.5)


def _kill_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                   capture_output=True, creationflags=NO_WINDOW)


def kill_strays():
    """Kill helpers left running from our tools folder by an earlier crash."""
    tools = os.path.normcase(TOOLS)
    me = os.getpid()
    for p in psutil.process_iter(["exe"]):
        try:
            exe = p.info["exe"] or ""
            if p.pid != me and exe and os.path.normcase(exe).startswith(tools):
                p.kill()
        except (psutil.Error, OSError):
            pass


def cleanup(*_):
    global _stopping
    if _stopping:
        return
    _stopping = True
    with _children_lock:
        kids = list(_children)
    for p in kids:
        if p.poll() is None:
            _kill_tree(p.pid)
    kill_strays()
    stop_etw()
    stop = globals().get("hotspot_stop")
    if stop:
        stop()


atexit.register(cleanup)
for _name in ("SIGINT", "SIGTERM", "SIGBREAK"):
    if hasattr(signal, _name):
        signal.signal(getattr(signal, _name), lambda *_: (cleanup(), os._exit(0)))

# The console window's close button, logoff and shutdown.
_HANDLER_T = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)
_console_handler = _HANDLER_T(lambda _ctrl: (cleanup(), False)[1])
try:
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_handler, True)
except (AttributeError, OSError):
    pass


# ---------------------------------------------------------------- watchdog-managed threads
_gens = {}                           # loop name -> generation number
_beats = {}                          # loop name -> last time it showed life
_loops = {}                          # loop name -> function(gen)


def beat(name):
    _beats[name] = time.time()


def alive(name, gen):
    return _gens.get(name) == gen and not _stopping


def start_loop(name, fn):
    """Run fn(gen) in a thread. A newer generation replaces a stuck one."""
    _loops[name] = fn
    gen = _gens.get(name, 0) + 1
    _gens[name] = gen
    beat(name)

    def runner():
        try:
            fn(gen)
        except Exception as e:
            log(f"{name} stopped: {e!r}")
    threading.Thread(target=runner, daemon=True, name=f"{name}-{gen}").start()


# ---- idle mode: with no Kindle asking for pictures, nothing is measured or
# drawn - the GPU poller, sensor reader, FPS tracing, music/audio readers and
# the drawing all wait. The next picture request starts them again.
_active = threading.Event()
_last_req = [0.0]


def wait_active(name, gen):
    """Block while idle (still beating, so the watchdog leaves the loop alone)."""
    while not _active.is_set() and alive(name, gen):
        beat(name)
        _active.wait(5)


def wake():
    """A picture was asked for. True if this woke the hub from idle."""
    _last_req[0] = time.time()
    if _active.is_set():
        return False
    _active.set()
    log("picture asked for - sensors on")
    return True


def stop_etw():
    """End PresentMon's tracing session (killing PresentMon can leave it running)."""
    try:
        subprocess.run(["logman", "stop", "kindle_fps", "-ets"], capture_output=True,
                       timeout=10, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def go_idle():
    _active.clear()
    log(f"no picture asked for in {IDLE_AFTER_S} s - sensors off until the Kindle asks again")
    for name in ("gpu", "legion", "fps"):
        p = _helper_proc.get(name)
        if p is not None and p.poll() is None:
            _kill_tree(p.pid)
    stop_etw()


RESTARTABLE = ("media", "audio", "sampler")  # can hang inside Python: restart the loop
_helper_proc = {}                            # loop name -> its helper process
HELPER_SILENT_S = {"gpu": 30, "legion": 30}  # these print every 1-1.5 s; silence = stuck
# (PresentMon is quiet whenever nothing is drawing, so its silence is normal.)


def watchdog():
    while not _stopping:
        time.sleep(5)
        now = time.time()
        for name in RESTARTABLE:
            if name in _loops and now - _beats.get(name, now) > 20:
                log(f"{name} looks stuck - restarting it")
                start_loop(name, _loops[name])
        if _active.is_set() and now - _last_req[0] > IDLE_AFTER_S:
            go_idle()
        for name, limit in HELPER_SILENT_S.items():
            p = _helper_proc.get(name)
            if _active.is_set() and p is not None and p.poll() is None and now - _beats.get(name, now) > limit:
                log(f"{name} helper went silent - restarting it")
                _kill_tree(p.pid)                 # its loop starts a fresh one
                beat(name)
        kindle_watch(now)


# ---------------------------------------------------------------- admin
def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except (AttributeError, OSError):
        return False


def elevate():
    """Relaunch elevated. True if the elevated copy started (we should exit)."""
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, ""
    else:
        exe, params = sys.executable, f'"{os.path.abspath(__file__)}"'
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1) > 32


# ---------------------------------------------------------------- static info
def _cpu_name():
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        name = winreg.QueryValueEx(key, "ProcessorNameString")[0]
        for junk in ("(R)", "(TM)", "Intel ", "AMD "):
            name = name.replace(junk, "")
        return " ".join(name.split())
    except OSError:
        return "CPU"


NVIDIA_SMI = shutil.which("nvidia-smi")


def _gpu_name():
    if not NVIDIA_SMI:
        return "GPU"
    try:
        out = subprocess.run(
            [NVIDIA_SMI, "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5,
            creationflags=NO_WINDOW).stdout.strip().splitlines()[0]
        for junk in ("NVIDIA GeForce ", "NVIDIA ", " GPU"):
            out = out.replace(junk, "")
        return out.strip() or "GPU"
    except (OSError, subprocess.SubprocessError, IndexError):
        return "GPU"


CPU_NAME    = _cpu_name()
CPU_CORES   = psutil.cpu_count(logical=False)
CPU_THREADS = psutil.cpu_count(logical=True)
GPU_NAME    = _gpu_name()


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- GPU (nvidia-smi)
_gpu = {}
_gpu_lock = threading.Lock()
_GPU_QUERY = "utilization.gpu,temperature.gpu,clocks.gr,power.draw,memory.used,memory.total"


def gpu_loop(gen):
    """One long-running nvidia-smi that prints a line every second."""
    if not NVIDIA_SMI:
        log("nvidia-smi not found - GPU stats unavailable")
        while alive("gpu", gen):
            beat("gpu")
            time.sleep(5)
        return
    backoff = Backoff()
    while alive("gpu", gen):
        wait_active("gpu", gen)
        if not alive("gpu", gen):
            break
        started = time.time()
        try:
            p = spawn([NVIDIA_SMI, f"--query-gpu={_GPU_QUERY}",
                       "--format=csv,noheader,nounits", "-lms", "1000"],
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      text=True, bufsize=1)
        except OSError as e:
            log("nvidia-smi failed:", e)
            return
        _helper_proc["gpu"] = p
        for line in p.stdout:
            beat("gpu")
            parts = [x.strip() for x in line.split(",")]
            if len(parts) < 6:
                continue
            util, temp, clock, power, used, total = (_num(x) for x in parts[:6])
            with _gpu_lock:
                _gpu.update(
                    util=util, temp=temp, power=power,
                    clock_ghz=None if clock is None else clock / 1000,
                    vram_used_gb=None if used is None else used / 1024,
                    vram_total_gb=None if not total else total / 1024,
                    at=time.time())
        beat("gpu")
        if _active.is_set():
            backoff.wait(time.time() - started)  # stream ended; restart it


# ---------------------------------------------------------------- CPU temp/fan (Legion firmware)
# Reads the laptop's embedded controller through Lenovo's WMI interface, the
# same data Legion Space shows. Needs admin. Prints one JSON line per sample.
_LEGION_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$gz = Get-CimInstance -Namespace root\WMI -ClassName LENOVO_GAMEZONE_DATA | Select-Object -First 1
$om = Get-CimInstance -Namespace root\WMI -ClassName LENOVO_OTHER_METHOD  | Select-Object -First 1
$ids = @(0x04030001, 0x04030002, 0x05040000, 0x05050000)
function Out1($r) { if ($null -eq $r) { return $null }
  foreach ($n in 'Data','Value','ReturnValue') { $v = $r.$n; if ($null -ne $v) { return $v } }
  return $null }
while ($true) {
  $o = [ordered]@{ ok = [bool]($gz -or $om) }
  if ($gz) {
    $o.cpu_temp = Out1 (Invoke-CimMethod -InputObject $gz -MethodName GetCPUTemp)
    $o.gpu_temp = Out1 (Invoke-CimMethod -InputObject $gz -MethodName GetGPUTemp)
  }
  if ($om) { foreach ($i in $ids) {
    $o[('f{0:X8}' -f $i)] = Out1 (Invoke-CimMethod -InputObject $om -MethodName GetFeatureValue -Arguments @{ IDs = [uint32]$i })
  } }
  [Console]::Out.WriteLine(($o | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
  Start-Sleep -Milliseconds 1500
}
"""
_legion = {}
_legion_lock = threading.Lock()


def legion_loop(gen):
    enc = base64.b64encode(_LEGION_PS.encode("utf-16-le")).decode()
    backoff = Backoff()
    while alive("legion", gen):
        wait_active("legion", gen)
        if not alive("legion", gen):
            break
        started = time.time()
        try:
            p = spawn(["powershell", "-NoProfile", "-NonInteractive",
                       "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      text=True, bufsize=1)
        except OSError as e:
            log("Legion sensor reader failed:", e)
            return
        _helper_proc["legion"] = p
        for line in p.stdout:
            beat("legion")
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            data["at"] = time.time()
            with _legion_lock:
                _legion.clear()
                _legion.update(data)
        beat("legion")
        if _active.is_set():
            backoff.wait(time.time() - started)  # reader died; restart it


def _in_range(v, lo, hi):
    v = _num(v)
    return v if v is not None and lo <= v <= hi else None


def read_cpu_sensors():
    with _legion_lock:
        raw = dict(_legion)
    if time.time() - raw.get("at", 0) > 6:
        return None, None
    # GetCPUTemp reports 0 on this model; the capability reading works.
    temp = _in_range(raw.get("cpu_temp"), 15, 115) or \
        _in_range(raw.get("f05040000"), 15, 115)
    fan = _in_range(raw.get("f04030001"), 0, 12000)
    return temp, fan


# ---------------------------------------------------------------- FPS (PresentMon)
_frames = deque()            # (time, "app|pid") for each presented frame
_frames_lock = threading.Lock()
_fps_by_app = {}


def _presentmon():
    d = os.path.join(TOOLS, "PresentMon")
    if os.path.isdir(d):
        for f in sorted(os.listdir(d)):
            if f.lower().startswith("presentmon") and f.lower().endswith(".exe"):
                return os.path.join(d, f)
    return None


def fps_loop(gen):
    pm = _presentmon()
    if not pm:
        log("PresentMon not found - FPS unavailable")
        while alive("fps", gen):
            beat("fps")
            time.sleep(5)
        return
    backoff = Backoff()
    while alive("fps", gen):
        wait_active("fps", gen)
        if not alive("fps", gen):
            break
        started = time.time()
        try:
            p = spawn([pm, "--output_stdout", "--stop_existing_session",
                       "--session_name", "kindle_fps"],
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True, bufsize=1)
        except OSError as e:
            log("PresentMon failed:", e)
            return
        app_i = pid_i = -1
        for line in p.stdout:
            beat("fps")
            parts = line.strip().split(",")
            if len(parts) < 2:
                continue
            if app_i < 0:                          # still waiting for the header
                cols = [c.strip().lower() for c in parts]
                if "application" in cols:
                    app_i = cols.index("application")
                    pid_i = cols.index("processid") if "processid" in cols else -1
                continue
            app = parts[app_i].strip().lower() if app_i < len(parts) else "?"
            if app in FPS_IGNORE:
                continue
            pid = parts[pid_i].strip() if 0 <= pid_i < len(parts) else ""
            with _frames_lock:
                _frames.append((time.time(), f"{app}|{pid}"))
        beat("fps")
        if _active.is_set():
            backoff.wait(time.time() - started)  # PresentMon exited; restart it


_game = {"on": False, "hits": 0, "misses": 0}


def current_fps():
    """Frames per second of the busiest non-ignored app. The FPS card appears
    after 2 s of game-like frame rates and goes away after 4 s without, so it
    doesn't flicker."""
    now = time.time()
    with _frames_lock:
        while _frames and now - _frames[0][0] > 1.0:
            _frames.popleft()
        counts = {}
        for _t, key in _frames:
            counts[key] = counts.get(key, 0) + 1
    _fps_by_app.clear()
    _fps_by_app.update(counts)
    top = max(counts.values(), default=0)
    if top >= MIN_FPS:
        _game["hits"] += 1
        _game["misses"] = 0
        if _game["hits"] >= 2:
            _game["on"] = True
    else:
        _game["misses"] += 1
        _game["hits"] = 0
        if _game["misses"] >= 4:
            _game["on"] = False
    return float(top) if _game["on"] else None


# ---------------------------------------------------------------- Start menu (app names)
_start_apps = {}             # app id (lower) -> Start menu name


def resolve_apps():
    """Start menu names, so the player can say "Apple Music" rather than an app id."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | ForEach-Object { $_.AppID + \"`t\" + $_.Name }"],
            capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        aid, _, name = line.partition("	")
        if aid and name:
            _start_apps.setdefault(aid.strip().lower(), name.strip())


def app_name(app_id):
    low = (app_id or "").lower()
    for key, name in APP_NAMES.items():
        if key in low:
            return name
    if app_id and not low.endswith(".exe") and low in _start_apps:
        return _start_apps[low]
    base = (app_id or "").split("!")[-1].split("\\")[-1]
    if base.lower().endswith(".exe"):
        base = base[:-4]
    return base[:1].upper() + base[1:] if base else "Unknown app"


# ---------------------------------------------------------------- Windows media (SMTC)
from winrt.windows.media.control import (                              # noqa: E402
    GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
)
from winrt.windows.storage.streams import Buffer, InputStreamOptions    # noqa: E402

STATUS_NAMES = {Status.PLAYING: "playing", Status.PAUSED: "paused",
                Status.STOPPED: "stopped", Status.CHANGING: "loading"}

_state = {"media": None, "audio": [], "volume": None, "muted": False}
_state_lock = threading.Lock()
_art = {"key": None, "img": None, "n": 0}   # processed album art for the current track
# Browsers (Zen/Firefox) keep handing Windows the last video's thumbnail when a
# page has none of its own. So each picture is remembered with the track it
# first came with; the same picture on a different track is left out.
_ART_SEEN = os.path.join(HERE, "art_seen.json")   # kept across restarts
try:
    with open(_ART_SEEN, encoding="utf-8") as _f:
        _art_owner = {k: tuple(v) for k, v in json.load(_f).items()}
except (OSError, ValueError, TypeError):
    _art_owner = {}                         # sha1 of the picture -> (app, title, album)
_loop = None                                # asyncio loop that talks to Windows media
_mgr = None
_shown_id = None                            # app id of the session on screen
_idle_since = {}                            # app id -> when it stopped playing


def _secs(td):
    try:
        return td.total_seconds()
    except AttributeError:
        return (td or 0) / 1e7


async def _read_thumbnail(ref):
    stream = await ref.open_read_async()
    size = stream.size
    if not size or size > 8_000_000:
        return None
    buf = Buffer(size)
    await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
    return bytes(memoryview(buf))


async def _pick_session(mgr):
    """Keep the song on screen while it plays (or was paused only a moment
    ago, so tapping play again resumes it); otherwise whatever is playing,
    falling back to the session Windows calls current."""
    cur = mgr.get_current_session()
    sessions = list(mgr.get_sessions())
    now = time.time()
    for s in sessions:
        info = s.get_playback_info()
        aid = s.source_app_user_model_id
        if info and info.playback_status == Status.PLAYING:
            _idle_since.pop(aid, None)
        else:
            _idle_since.setdefault(aid, now)
    shown = next((s for s in sessions if s.source_app_user_model_id == _shown_id), None)
    if shown is not None and now - _idle_since.get(_shown_id, now) < STICKY_S:
        return shown
    if cur is not None:
        info = cur.get_playback_info()
        if info and info.playback_status == Status.PLAYING:
            return cur
    for s in sessions:
        info = s.get_playback_info()
        if info and info.playback_status == Status.PLAYING:
            return s
    return cur or (sessions[0] if sessions else None)


def _art_is_this_tracks(data, key):
    """False when the picture already belonged to another track (and isn't
    simply the same album's cover)."""
    app, title, _artist, album = key
    h = hashlib.sha1(data).hexdigest()
    owner = _art_owner.get(h)
    if owner is None:
        if len(_art_owner) > 200:
            _art_owner.clear()
        _art_owner[h] = (app, title, album)
        try:
            with open(_ART_SEEN, "w", encoding="utf-8") as f:
                json.dump(_art_owner, f)
        except OSError:
            pass
        return True
    if owner[1] == title or (album and owner[2] == album):
        return True
    log(f"ignoring old artwork the player re-sent for '{title[:40]}'")
    return False


async def _media_once():
    global _mgr, _shown_id
    if _mgr is None:
        _mgr = await SessionManager.request_async()
    s = await _pick_session(_mgr)
    _shown_id = s.source_app_user_model_id if s is not None else None
    if s is None:
        return None
    props = await s.try_get_media_properties_async()
    info = s.get_playback_info()
    tl = s.get_timeline_properties()
    status = STATUS_NAMES.get(info.playback_status, "stopped") if info else "stopped"

    start, end = _secs(tl.start_time), _secs(tl.end_time)
    pos = _secs(tl.position) - start
    dur = end - start
    if status == "playing":                # Windows only updates position now and then
        try:
            pos += (datetime.now(timezone.utc) - tl.last_updated_time).total_seconds()
        except (TypeError, AttributeError):
            pass
    if dur <= 0:
        pos = dur = None
    else:
        pos = max(0.0, min(pos, dur))

    title = (props.title or "").strip()
    artist = (props.artist or props.album_artist or "").strip()
    album = (props.album_title or "").strip()
    key = (s.source_app_user_model_id, title, artist, album)
    if key != _art["key"]:
        _art["key"], _art["img"] = key, None
        _art["n"] += 1
        if props.thumbnail is not None:
            try:
                data = await asyncio.wait_for(_read_thumbnail(props.thumbnail), 4)
                if data and _art_is_this_tracks(data, key):
                    _art["img"] = _process_art(data)
            except Exception as e:          # art is a nice-to-have
                log("couldn't read album art:", repr(e))

    ctl = info.controls if info else None
    return {
        "app": app_name(s.source_app_user_model_id),
        "app_id": s.source_app_user_model_id,
        "title": title, "artist": artist, "album": album, "status": status,
        "pos": pos, "dur": dur,
        "can_prev": bool(ctl and ctl.is_previous_enabled),
        "can_next": bool(ctl and ctl.is_next_enabled),
    }


async def _media_command(action):
    """Control the session that's on the Kindle's screen. None = no session."""
    if _mgr is None:
        return None
    s = next((x for x in _mgr.get_sessions()
              if x.source_app_user_model_id == _shown_id), None)
    if s is None:
        s = await _pick_session(_mgr)
    if s is None:
        return None
    if action == "play":
        return await s.try_toggle_play_pause_async()
    if action == "next":
        return await s.try_skip_next_async()
    if action == "prev":
        return await s.try_skip_previous_async()
    return False


def media_loop(gen):
    global _loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _loop = loop

    async def run():
        global _mgr
        while alive("media", gen):
            beat("media")
            if not _active.is_set():
                await asyncio.sleep(1.0)
                continue
            try:
                media = await asyncio.wait_for(_media_once(), 6)
            except Exception as e:
                if not isinstance(e, asyncio.TimeoutError):
                    log("media read error:", repr(e))
                media, _mgr = None, None    # get a fresh session manager next time
            with _state_lock:
                _state["media"] = media
            await asyncio.sleep(1.0)

    loop.run_until_complete(run())


# ---------------------------------------------------------------- audio apps + volume (Core Audio)
def audio_loop(gen):
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation, IAudioEndpointVolume
    from comtypes import CLSCTX_ALL
    comtypes.CoInitialize()
    endpoint = None
    while alive("audio", gen):
        beat("audio")
        if not _active.is_set():
            time.sleep(1.0)
            continue
        try:
            if endpoint is None:
                spk = AudioUtilities.GetSpeakers()
                ev = getattr(spk, "EndpointVolume", None)
                if ev is None:
                    iface = spk.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    ev = ctypes.cast(iface, ctypes.POINTER(IAudioEndpointVolume))
                endpoint = ev
            vol = round(endpoint.GetMasterVolumeLevelScalar() * 100)
            muted = bool(endpoint.GetMute())
            apps = {}
            for sess in AudioUtilities.GetAllSessions():
                proc = sess.Process
                if proc is None:            # system sounds
                    continue
                try:
                    peak = sess._ctl.QueryInterface(IAudioMeterInformation).GetPeakValue()
                    name = proc.name()
                except Exception:
                    continue
                if peak > 0.001:
                    nice = app_name(name)
                    apps[nice] = max(apps.get(nice, 0), peak)
            audio = sorted(apps.items(), key=lambda kv: -kv[1])
        except Exception as e:
            log("audio read error:", repr(e))
            endpoint, vol, muted, audio = None, None, False, []
        with _state_lock:
            _state["volume"], _state["muted"], _state["audio"] = vol, muted, audio
        time.sleep(0.5)


# ---------------------------------------------------------------- controls
_VK = {"voldown": 0xAE, "volup": 0xAF, "play": 0xB3, "next": 0xB0, "prev": 0xB1}


def _key(vk):
    u = ctypes.windll.user32
    u.keybd_event(vk, 0, 0, 0)
    u.keybd_event(vk, 0, 2, 0)


def command(action):
    if action not in _VK:
        return False
    if action in ("volup", "voldown"):
        for _ in range(2):                  # 2 steps = 4% per tap
            _key(_VK[action])
        return True
    result = None
    if _loop is not None:
        try:
            result = asyncio.run_coroutine_threadsafe(
                _media_command(action), _loop).result(timeout=3)
        except Exception:
            result = None
    if result is None:                      # no media session: use the media keys
        _key(_VK[action])
    return True


# ================================================================ layout (landscape 800x600)
# "Editorial" design (design_handoff_kindle_hud, style 1a): drawn at 1200x900,
# shown here at 2/3 scale. Tiny labels are kept at a size e-ink can show.
LW, LH = 800, 600
# Sized to be read from ~30 cm on the Kindle's 167 ppi screen.
L, R = 32, 768                              # side margins
TOP = 20
WX_BOT = 186                                # weather band content ends
WX_RULE = 200                               # the black rule under it
WL = (32, 236)                              # current conditions
GR = (264, 520)                             # today's graph column
CHART = (264, 512)                          # the graph itself
FC = (534, 768)                             # three-day forecast
MAIN_T, MAIN_B = 214, 592
# music: the art, with the song's details underneath it
ART = (32, 214, 260)                        # album art: x, y, size
SCRUB_Y = 482
TITLE_Y = 508                               # title (2 lines), then artist + buttons
CTRL_Y = 576
BTN_X = {"play": 238, "next": 278}
CTRL_HIT = (552, 600)                       # taps between these y values hit the buttons
BTN_ZONES = [("play", 206, 258), ("next", 258, 304)]
MUSIC_RULE = 306                            # hairline between music and stats
# stats: the whole rest of the main area, in two columns
ST = (326, 768)
ST_MID = 547                                # between the left and right halves
X_BTN = (728, 552, 768, 592)                # the close button, bottom right
X_ZONE = (716, 536, 800, 600)               # where a tap counts as the X (same as khub v12)


def native_to_land(nx, ny):
    """Kindle touch (portrait panel coordinates) -> landscape layout."""
    if ROTATE == 90:
        return LW - 1 - ny, nx
    if ROTATE == 270:
        return ny, LH - 1 - nx
    return nx, ny


def hit_test(lx, ly):
    if X_ZONE[0] <= lx <= X_ZONE[2] and X_ZONE[1] <= ly <= X_ZONE[3]:
        return ("exit",)
    if CTRL_HIT[0] <= ly <= CTRL_HIT[1]:
        for name, a, b in BTN_ZONES:
            if a <= lx < b:
                return ("cmd", name)
    ax, ay, asz = ART
    if ax - 6 <= lx <= ax + asz + 6 and ay - 6 <= ly <= ay + asz + 6:
        return ("cmd", "play")                  # tapping the album art plays / pauses
    return None


# ================================================================ drawing
# Design colours, snapped to the Kindle's 16 grays.
BG, INK = 255, 0
SEC, TER, TER2 = 34, 51, 68                 # darker than the design's #555/#666/#777: easier to read on e-ink
HAIR, DIVIDER, TRACK = 187, 204, 204        # #bbb / #c4c4bf / #d4d4cf
CHART_FILL, SHADOW, BLOCK_SHADOW = 221, 221, 204   # #e2e2dd / #d6d6d0 / #c9c9c3
FG, DIM = INK, SEC

_FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_LOCAL_FONTS = os.path.join(HERE, "fonts")  # drop the design's .ttf files here
_fonts = {}


def font(names, size):
    key = (names, size)
    if key not in _fonts:
        for n in names.split("|"):
            try:
                _fonts[key] = ImageFont.truetype(os.path.join(_FONT_DIR, n), size)
                break
            except OSError:
                continue
        else:
            _fonts[key] = ImageFont.load_default()
    return _fonts[key]


def _local(name):
    return os.path.join(_LOCAL_FONTS, name)


# Schibsted Grotesk + IBM Plex Mono if they're in fonts\, else the closest Windows fonts
DISP   = _local("SchibstedGrotesk-Regular.ttf") + "|segoeui.ttf|arial.ttf"
DISP_M = _local("SchibstedGrotesk-Medium.ttf") + "|seguisb.ttf|segoeui.ttf|arial.ttf"
DISP_S = _local("SchibstedGrotesk-SemiBold.ttf") + "|seguisb.ttf|segoeuib.ttf|arialbd.ttf"
DISP_B = _local("SchibstedGrotesk-Bold.ttf") + "|segoeuib.ttf|arialbd.ttf"
MONO   = _local("IBMPlexMono-Regular.ttf") + "|consola.ttf"
MONO_S = _local("IBMPlexMono-SemiBold.ttf") + "|consolab.ttf"
CJK, CJKB = "msyh.ttc|YuGothM.ttc", "msyhbd.ttc|msyh.ttc|YuGothB.ttc"


def _tw(d, text, fnt, track=0):
    return d.textlength(text, font=fnt) + track * max(0, len(text) - 1)


def put(d, xy, text, fnt, fill=INK, anchor="la", track=0, shadow=0):
    """Text with letter-spacing (track, px) and the design's offset
    "double layer" shadow. Returns the right edge."""
    x, y = xy
    w = _tw(d, text, fnt, track)
    x -= {"m": w / 2, "r": w}.get(anchor[0], 0)

    def go(ox, col):
        if not track:
            d.text((x + ox, y + ox), text, font=fnt, fill=col, anchor="l" + anchor[1])
            return
        # letters one by one, all on the line's own baseline (a letter's own
        # top would make them jump up and down)
        base = y + d.textbbox((0, 0), text, font=fnt, anchor="l" + anchor[1])[1] \
            - d.textbbox((0, 0), text, font=fnt, anchor="ls")[1]
        cx = x + ox
        for ch in text:
            d.text((cx, base + ox), ch, font=fnt, fill=col, anchor="ls")
            cx += d.textlength(ch, font=fnt) + track
    if shadow:
        go(shadow, SHADOW)
    go(0, fill)
    return x + w


def spread(d, x0, x1, y, items, anchor_v="m"):
    """Lay items out like CSS space-between. items: [(width, draw(x))]."""
    total = sum(w for w, _ in items)
    gap = (x1 - x0 - total) / max(1, len(items) - 1)
    x = x0
    for w, draw in items:
        draw(x)
        x += w + gap


def _x_button(d):
    x0, y0, x1, y1 = X_BTN
    d.rectangle(X_BTN, outline=INK, width=2)
    cx, cy, s = (x0 + x1) / 2, (y0 + y1) / 2, 7
    d.line([cx - s, cy - s, cx + s, cy + s], fill=INK, width=3)
    d.line([cx - s, cy + s, cx + s, cy - s], fill=INK, width=3)


def stat_sections():
    """Stats area: FPS | network, GPU | CPU, then memory beside the X; rows
    spread top to bottom (space-between)."""
    rows = [("a", 96), ("b", 164), ("c", 50)]
    gap = (MAIN_B - MAIN_T - sum(h for _, h in rows)) / (len(rows) - 1)
    y, ys = MAIN_T, {}
    for k, h in rows:
        ys[k] = (round(y), round(y + h))
        y += h + gap
    lx0, lx1, rx0, rx1 = ST[0], ST_MID - 12, ST_MID + 12, ST[1]
    return {"fps": (lx0, ys["a"][0], lx1, ys["a"][1]), "net": (rx0, ys["a"][0], rx1, ys["a"][1]),
            "gpu": (lx0, ys["b"][0], lx1, ys["b"][1]), "cpu": (rx0, ys["b"][0], rx1, ys["b"][1]),
            "mem": (lx0, ys["c"][0], X_BTN[0] - 16, ys["c"][1])}


_static = {}


def build_static():
    """The parts that never change: rules, hairlines, the art's shadow, X."""
    img = Image.new("L", (LW, LH), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([L, WX_RULE, R, WX_RULE + 1], fill=INK)                 # 1.5 px rule
    for i in range(3):                                                  # forecast dividers
        x = round(FC[0] + (FC[1] - FC[0]) * i / 3)
        d.line([x, TOP, x, WX_BOT], fill=DIVIDER)
    d.line([MUSIC_RULE, MAIN_T, MUSIC_RULE, MAIN_B], fill=HAIR)
    sec = stat_sections()
    for k in ("fps", "gpu"):                                            # under each row
        y = (sec[k][3] + sec["gpu" if k == "fps" else "mem"][1]) // 2
        d.line([ST[0], y, ST[1], y], fill=HAIR)
    for k in ("gpu",):                                                  # between GPU and CPU
        d.line([ST_MID, sec[k][1] + 4, ST_MID, sec[k][3] - 4], fill=HAIR)
    ax, ay, asz = ART
    d.rectangle([ax + 4, ay + 4, ax + asz + 3, ay + asz + 3], fill=SHADOW)  # offset shadow
    _x_button(d)
    return img, sec


def static_layer():
    if "base" not in _static:
        _static["base"] = build_static()
    return _static["base"]


def _supersample(size, draw_fn, k=4):
    big = Image.new("L", (size * k, size * k), 0)
    draw_fn(ImageDraw.Draw(big), size * k)
    return big.resize((size, size), Image.LANCZOS)


# ---- smooth (anti-aliased) shapes ------------------------------------------------
_aa_cache = {}


def _aa(img, cx, cy, half, color, fn, key=None):
    """Draw fn at 4x size around (cx, cy) and scale it down: smooth edges.
    fn(d, P, S) draws white on black; P(x, y) maps offsets from the centre."""
    S = 4
    n = int(half * 2)
    if key is None or key not in _aa_cache:
        m = Image.new("L", (n * S, n * S), 0)
        fn(ImageDraw.Draw(m), lambda x, y: ((half + x) * S, (half + y) * S), S)
        m = m.resize((n, n), Image.LANCZOS)
        if key is not None:
            _aa_cache[key] = m
    else:
        m = _aa_cache[key]
    img.paste(color, (int(round(cx - half)), int(round(cy - half))), m)


def _aa_circle(img, cx, cy, r, fill, outline=None, width=2):
    def disc(d, P, S):
        d.ellipse([P(-r, -r), P(r, r)], fill=255)
    _aa(img, cx, cy, r + 2, fill, disc, ("disc", r))
    if outline is not None:
        def ring(d, P, S):
            d.ellipse([P(-r, -r), P(r, r)], fill=255)
            d.ellipse([P(-r + width, -r + width), P(r - width, r - width)], fill=0)
        _aa(img, cx, cy, r + 2, outline, ring, ("ring", r, width))


# ---- control glyphs ----------------------------------------------------------
def draw_ctrl(img, kind, cx, cy, color, k=1.0):
    def glyph(d, P, S):
        if kind in ("prev", "next"):
            sg = 1 if kind == "next" else -1
            for off in (-11, 9):
                x0 = sg * off * k
                d.polygon([P(x0 - sg * 10 * k, -13 * k), P(x0 - sg * 10 * k, 13 * k),
                           P(x0 + sg * 10 * k, 0)], fill=255)
            d.rounded_rectangle([P(sg * 23 * k - 2.2, -13 * k), P(sg * 23 * k + 2.2, 13 * k)],
                                radius=1.5 * S, fill=255)
        elif kind == "play":
            d.polygon([P(-9 * k, -15 * k), P(-9 * k, 15 * k), P(16 * k, 0)], fill=255)
        elif kind == "pause":
            for x in (-11, 4):
                d.rounded_rectangle([P(x * k, -14 * k), P((x + 7) * k, 14 * k)],
                                    radius=2.5 * k * S, fill=255)
        elif kind in ("voldown", "volup"):
            d.rectangle([P(-24 * k, -6 * k), P(-16 * k, 6 * k)], fill=255)
            d.polygon([P(-16 * k, -6 * k), P(-6 * k, -14 * k), P(-6 * k, 14 * k), P(-16 * k, 6 * k)],
                      fill=255)
            t = max(3, 4 * k) / 2
            d.rounded_rectangle([P(3 * k, -t), P(19 * k, t)], radius=t * S, fill=255)
            if kind == "volup":
                d.rounded_rectangle([P(11 * k - t, -8 * k), P(11 * k + t, 8 * k)], radius=t * S, fill=255)
    _aa(img, cx, cy, 30 * k + 4, color, glyph, ("ctrl", kind, round(k, 3)))


def _note(d, cx, cy, s, color):
    d.ellipse([cx - 62 * s, cy + 30 * s, cx - 18 * s, cy + 62 * s], fill=color)
    d.ellipse([cx + 18 * s, cy + 14 * s, cx + 62 * s, cy + 46 * s], fill=color)
    d.rectangle([cx - 24 * s, cy - 58 * s, cx - 16 * s, cy + 46 * s], fill=color)
    d.rectangle([cx + 56 * s, cy - 74 * s, cx + 64 * s, cy + 30 * s], fill=color)
    d.polygon([(cx - 24 * s, cy - 58 * s), (cx + 64 * s, cy - 74 * s),
               (cx + 64 * s, cy - 50 * s), (cx - 24 * s, cy - 34 * s)], fill=color)


# ---- text helpers ------------------------------------------------------------
def _needs_cjk(s):
    return any(ord(c) > 0x2E80 for c in s)


def _fit(d, text, fnt, width, lines=1):
    """Wrap into at most `lines` lines no wider than `width`, adding an
    ellipsis when it doesn't fit."""
    cjk = _needs_cjk(text)
    words, sep, out, cur = (list(text) if cjk else text.split()), ("" if cjk else " "), [], ""
    for w in words:
        trial = (cur + sep + w) if cur else w
        if d.textlength(trial, font=fnt) <= width:
            cur = trial
        else:
            if cur:
                out.append(cur)
            cur = w
            if len(out) == lines:
                break
    if cur and len(out) < lines:
        out.append(cur)
    if len(sep.join(out).replace(" ", "")) < len(text.replace(" ", "")) and out:
        last = out[-1]
        while last and d.textlength(last + "\u2026", font=fnt) > width:
            last = last[:-1]
        out[-1] = last.rstrip() + "\u2026"
    return out or [""]


def _mmss(s):
    if s is None:
        return "--:--"
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _num_s(v, dec=0):
    return "--" if v is None else f"{v:.{dec}f}"


def _rate(bps):
    if bps is None:
        return "--"
    for unit, div in (("MB/s", 1e6), ("KB/s", 1e3)):
        if bps >= div:
            return f"{bps / div:.1f} {unit}"
    return f"{bps:.0f} B/s"


def _segbar(d, rect, pct, n):
    x0, y0, x1, y1 = rect
    x0, y0, x1, y1 = x0 + 3, y0 + 3, x1 - 3, y1 - 2
    gap = 2
    seg = (x1 - x0 - (n - 1) * gap) / n
    filled = round((pct or 0) / 100 * n)
    for i in range(n):
        if i < filled:
            a = x0 + i * (seg + gap)
            d.rectangle([a, y0, a + seg, y1], fill=FG)


# ---- weather -------------------------------------------------------------------
# Open-Meteo forecast + air quality (free, no key). Fetched in the background;
# the last one is kept in weather.json so the bar fills in straight away.
_wx = {"fc": None, "aq": None, "place": None, "at": 0.0, "error": "", "stamp": 0}
_wx_lock = threading.Lock()
WX_FILE = os.path.join(HERE, "weather.json")

WMO = {0: ("Clear", "clear"), 1: ("Mainly clear", "clear"), 2: ("Partly cloudy", "partly"),
       3: ("Overcast", "cloud"), 45: ("Fog", "fog"), 48: ("Freezing fog", "fog"),
       51: ("Light drizzle", "drizzle"), 53: ("Drizzle", "drizzle"), 55: ("Heavy drizzle", "drizzle"),
       56: ("Freezing drizzle", "drizzle"), 57: ("Freezing drizzle", "drizzle"),
       61: ("Light rain", "rain"), 63: ("Rain", "rain"), 65: ("Heavy rain", "rain"),
       66: ("Freezing rain", "rain"), 67: ("Freezing rain", "rain"),
       71: ("Light snow", "snow"), 73: ("Snow", "snow"), 75: ("Heavy snow", "snow"),
       77: ("Snow grains", "snow"), 80: ("Light showers", "rain"), 81: ("Showers", "rain"),
       82: ("Heavy showers", "rain"), 85: ("Snow showers", "snow"), 86: ("Snow showers", "snow"),
       95: ("Thunderstorm", "storm"), 96: ("Storm with hail", "storm"), 99: ("Storm with hail", "storm")}
# US AQI bands: (upper limit, name, gray used in the graph's AQI strip)
AQI_BANDS = [(50, "GOOD", 221), (100, "MODERATE", 170), (150, "POOR", 119),
             (200, "UNHEALTHY", 68), (300, "SEVERE", 34), (10 ** 9, "HAZARDOUS", 0)]


def aqi_band(v):
    for top, name, shade in AQI_BANDS:
        if v <= top:
            return name, shade
    return AQI_BANDS[-1][1:]


def _get_json(url):
    """HTTPS GET (Windows' proxy settings are used, e.g. a college proxy)."""
    req = urllib.request.Request(url, headers={"User-Agent": "LegionHub/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def _find_place(cached):
    """Where to show weather for: WEATHER_PLACE, else worked out from this
    PC's internet address (once a day), else the last place that worked."""
    if WEATHER_PLACE.strip():
        p = [s.strip() for s in WEATHER_PLACE.split(",")]
        return dict(lat=float(p[0]), lon=float(p[1]), name=", ".join(p[2:]) or "Here", at=time.time())
    if cached and time.time() - cached.get("at", 0) < 86400:
        return cached
    err = None
    for url in ("https://ipwho.is/", "https://ipapi.co/json/"):
        try:
            j = _get_json(url)
            if j.get("latitude") is not None:
                return dict(lat=round(float(j["latitude"]), 2), lon=round(float(j["longitude"]), 2),
                            name=j.get("city") or "Here", at=time.time())
        except Exception as e:                              # noqa: BLE001 - try the next one
            err = e
    if cached:
        return cached
    raise RuntimeError(f"couldn't work out the location ({err})")


def fetch_weather():
    with _wx_lock:
        cached = _wx["place"]
    place = _find_place(cached)
    q = f"latitude={place['lat']}&longitude={place['lon']}&timezone=auto&forecast_days=4"
    fc = _get_json(
        "https://api.open-meteo.com/v1/forecast?" + q +
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,is_day,wind_speed_10m"
        "&hourly=temperature_2m,relative_humidity_2m,precipitation_probability,weather_code,is_day"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
        "sunrise,sunset,uv_index_max")
    try:
        aq = _get_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + q +
                       "&current=us_aqi&hourly=us_aqi")
    except Exception as e:                                  # noqa: BLE001 - weather without AQI
        log(f"weather: air quality unavailable ({e})")
        aq = None
    with _wx_lock:
        _wx.update(fc=fc, aq=aq, place=place, at=time.time(), error="", stamp=_wx["stamp"] + 1)
        snap = {k: _wx[k] for k in ("fc", "aq", "place", "at")}
    try:
        with open(WX_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f)
    except OSError:
        pass


def weather_loop():
    try:
        with open(WX_FILE, encoding="utf-8") as f:
            snap = json.load(f)
        with _wx_lock:
            _wx.update({k: snap.get(k) for k in ("fc", "aq", "place")}, at=float(snap.get("at") or 0),
                       stamp=_wx["stamp"] + 1)
    except (OSError, ValueError, TypeError):
        pass
    ok_before = None
    while not _stopping:
        try:
            fetch_weather()
            wait = WEATHER_EVERY_S
            if ok_before is not True:
                v = weather_view()
                if v:
                    log(f"weather: {v['place']} {_num_s(v['temp'])}°C, "
                        f"AQI {_num_s(v['aqi'])}, {v['cond']}")
            ok_before = True
        except Exception as e:                              # noqa: BLE001
            wait = 120
            with _wx_lock:
                _wx["error"] = str(e)[:120]
            if ok_before is not False:
                log(f"weather: couldn't update ({e}) - retrying every 2 min")
            ok_before = False
        end = time.time() + wait
        while time.time() < end and not _stopping:
            time.sleep(1)


DAY_TEXT = {0: "Sunny", 1: "Mostly sunny", 2: "Partly cloudy", 3: "Cloudy"}


def weather_view():
    """Today's numbers, in the forecast place's own time, ready to draw."""
    with _wx_lock:
        fc, aq, place, at, stamp = _wx["fc"], _wx["aq"], _wx["place"], _wx["at"], _wx["stamp"]
    if not fc:
        return None
    try:
        off = int(fc.get("utc_offset_seconds") or 0)
        now = datetime.fromtimestamp(time.time() + off, tz=timezone.utc)
        today = now.strftime("%Y-%m-%d")
        H = fc["hourly"]
        i0 = H["time"].index(today + "T00:00")
        temps = list(H["temperature_2m"][i0:i0 + 24])
        if len(temps) < 24 or any(t is None for t in temps):
            return None
        now_h = now.hour + now.minute / 60
        hr = now.hour
        fresh = time.time() - at < 3600
        cur = fc.get("current") or {}
        if fresh and cur.get("temperature_2m") is not None:
            temp, feels, hum = cur["temperature_2m"], cur.get("apparent_temperature"), cur.get("relative_humidity_2m")
            code, is_day, wind = cur.get("weather_code"), cur.get("is_day", 1), cur.get("wind_speed_10m")
        else:                                     # old forecast: read this hour off it
            temp, feels, hum = temps[hr], None, H["relative_humidity_2m"][i0 + hr]
            code, is_day, wind = H["weather_code"][i0 + hr], H["is_day"][i0 + hr], None
        cond = WMO.get(code, ("--",))[0]
        if not is_day and code in (0, 1):
            cond = "Clear night"
        aqi = None
        if aq and aq.get("hourly"):
            if fresh:
                aqi = (aq.get("current") or {}).get("us_aqi")
            if aqi is None and today + "T00:00" in aq["hourly"]["time"]:
                aqi = aq["hourly"]["us_aqi"][aq["hourly"]["time"].index(today + "T00:00") + hr]
        D = fc["daily"]
        d0 = D["time"].index(today)
        days = []
        for j in range(d0 + 1, min(d0 + 4, len(D["time"]))):
            c = D["weather_code"][j]
            days.append(dict(day=datetime.strptime(D["time"][j], "%Y-%m-%d").strftime("%a").upper(),
                             code=c, hi=D["temperature_2m_max"][j], lo=D["temperature_2m_min"][j],
                             cond=DAY_TEXT.get(c, WMO.get(c, ("--",))[0])))
        return dict(
            stamp=stamp, place=(place or {}).get("name") or "", date=now.strftime("%a %d %b").upper(),
            temp=temp, feels=feels, hum=hum, wind=wind, code=code, day=bool(is_day), cond=cond, aqi=aqi,
            hi=D["temperature_2m_max"][d0], lo=D["temperature_2m_min"][d0],
            temps=temps, now_h=now_h, stale=time.time() - at > 3 * 3600, days=days)
    except (KeyError, ValueError, IndexError, TypeError):
        return None


# -- weather icons: thin outline symbols (like Material Symbols Rounded, weight
# 300), drawn at 4x and scaled down so the edges are smooth
_wxi_cache = {}


def wx_icon(kind, size, night=False):
    """A mask (255 = ink) for a weather symbol."""
    key = (kind, size, night)
    if key in _wxi_cache:
        return _wxi_cache[key]
    S = size * 4
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    w = max(4, round(S * 0.05))                  # stroke width

    def stroke(a, b):
        d.line([a, b], fill=255, width=w)
        for x, y in (a, b):                      # rounded caps
            d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=255)

    def sun(cx, cy, r, rays=range(8)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
        d.ellipse([cx - r + w, cy - r + w, cx + r - w, cy + r - w], fill=0)
        for k in rays:
            a = k * math.pi / 4
            stroke((cx + math.cos(a) * r * 1.55, cy + math.sin(a) * r * 1.55),
                   (cx + math.cos(a) * r * 2.0, cy + math.sin(a) * r * 2.0))

    def moon(cx, cy, r, flip=False):
        a = Image.new("L", (S, S), 0)
        da = ImageDraw.Draw(a)
        da.ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
        if flip:                                 # body on the upper right (peeking over a cloud)
            da.ellipse([cx - r * 1.6, cy - r * 0.6, cx + r * 0.2, cy + r * 1.2], fill=0)
        else:
            da.ellipse([cx - r * 0.2, cy - r * 1.2, cx + r * 1.6, cy + r * 0.6], fill=0)
        inner = a.filter(ImageFilter.MinFilter(2 * w + 1))     # shrink by the stroke width
        m.paste(255, (0, 0), ImageChops.subtract(a, inner))

    def cloud(ox, oy, s, gap=0):
        f = Image.new("L", (S, S), 0)
        df = ImageDraw.Draw(f)
        for k, (a, b, c, e) in (("e", (0.08, 0.42, 0.50, 0.84)), ("e", (0.28, 0.20, 0.76, 0.68)),
                                ("e", (0.54, 0.40, 0.94, 0.80)), ("r", (0.28, 0.58, 0.76, 0.84))):
            box = [ox + a * S * s, oy + b * S * s, ox + c * S * s, oy + e * S * s]
            (df.ellipse if k == "e" else df.rectangle)(box, fill=255)
        if gap:                                  # clear a gap around it (sun / moon behind)
            m.paste(0, (0, 0), f.filter(ImageFilter.MaxFilter(2 * int(gap) + 1)))
        inner = f.filter(ImageFilter.MinFilter(2 * w + 1))
        m.paste(255, (0, 0), ImageChops.subtract(f, inner))   # outline only

    if kind == "clear":
        if night:
            moon(S * 0.46, S * 0.54, S * 0.30)
        else:
            sun(S / 2, S / 2, S * 0.17)
    elif kind == "partly":
        if night:
            moon(S * 0.62, S * 0.34, S * 0.24, flip=True)
        else:                                    # rays only where the cloud isn't
            sun(S * 0.62, S * 0.36, S * 0.13, rays=(5, 6, 7, 0))
        cloud(0, S * 0.14, 0.80, gap=w * 1.4)
    elif kind == "fog":
        for i, (a, b) in enumerate(((0.18, 0.82), (0.10, 0.70), (0.26, 0.90), (0.14, 0.62))):
            y = S * (0.30 + i * 0.15)
            stroke((S * a, y), (S * b, y))
    else:
        cloud(S * 0.04, 0 if kind == "cloud" else -S * 0.12, 0.92)
        if kind == "rain":
            for x in (0.34, 0.52, 0.70):
                stroke((S * x, S * 0.76), (S * (x + 0.05), S * 0.90))
        elif kind == "drizzle":
            for x, y in ((0.34, 0.82), (0.52, 0.88), (0.70, 0.82)):
                r = w * 0.9
                d.ellipse([S * x - r, S * y - r, S * x + r, S * y + r], fill=255)
        elif kind == "snow":
            for x, y in ((0.34, 0.84), (0.52, 0.90), (0.70, 0.84)):
                for a in (0, math.pi / 3, 2 * math.pi / 3):
                    dx, dy = math.cos(a) * S * 0.05, math.sin(a) * S * 0.05
                    stroke((S * x - dx, S * y - dy), (S * x + dx, S * y + dy))
        elif kind == "storm":
            pts = [(0.56, 0.60), (0.44, 0.80), (0.53, 0.80), (0.47, 0.96), (0.64, 0.74), (0.55, 0.74), (0.61, 0.60)]
            d.polygon([(S * x, S * y) for x, y in pts], fill=255)
    out = m.resize((size, size), Image.LANCZOS)
    _wxi_cache[key] = out
    return out


def _wx_paste(img, code, cx, y, size, night=False):
    kind = WMO.get(code, ("", "cloud"))[1] if code is not None else "cloud"
    img.paste(INK, (int(round(cx - size / 2)), int(y)), wx_icon(kind, size, night))


# -- today's graph
def _spline(pts, steps=10):
    """Catmull-Rom curve through the points (same as the design's Bezier smoothing)."""
    if len(pts) < 3:
        return pts
    p = [pts[0]] + pts + [pts[-1]]
    out = []
    for i in range(1, len(p) - 2):
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = p[i - 1], p[i], p[i + 1], p[i + 2]
        for s in range(steps):
            t = s / steps
            t2, t3 = t * t, t * t * t
            out.append((0.5 * (2 * x1 + (x2 - x0) * t + (2 * x0 - 5 * x1 + 4 * x2 - x3) * t2
                               + (3 * x1 - x0 - 3 * x2 + x3) * t3),
                        0.5 * (2 * y1 + (y2 - y0) * t + (2 * y0 - 5 * y1 + 4 * y2 - y3) * t2
                               + (3 * y1 - y0 - 3 * y2 + y3) * t3)))
    out.append(pts[-1])
    return out


CH_TOP, CH_BASE = 74, 160                    # graph area: top of the "now" line .. baseline
_chart_cache = {}


def wx_chart(v):
    """Filled temperature curve with the now marker, drawn at 4x and scaled
    down; redrawn every 10 minutes. Returns (picture, peak label spot)."""
    key = (v["stamp"], int(v["now_h"] * 6))
    if key in _chart_cache:
        return _chart_cache[key]
    K = 4
    w, h = CHART[1] - CHART[0] + 8, CH_BASE - CH_TOP + 8
    img = Image.new("L", (w * K, h * K), BG)
    d = ImageDraw.Draw(img)
    temps = v["temps"]
    lo, hi = math.floor(min(temps)) - 2, math.ceil(max(temps)) + 2
    cw = CHART[1] - CHART[0]
    span = (CH_BASE - CH_TOP) - 26                # room above the peak for its label
    X = lambda i: (4 + i / 23 * cw) * K
    Y = lambda t: (4 + (CH_BASE - CH_TOP) - (t - lo) / (hi - lo) * span) * K
    pts = _spline([(X(i), Y(t)) for i, t in enumerate(temps)])
    base = (4 + CH_BASE - CH_TOP) * K
    d.polygon(pts + [(pts[-1][0], base), (pts[0][0], base)], fill=CHART_FILL)
    d.line(pts, fill=INK, width=round(2.2 * K), joint="curve")
    d.rectangle([X(0), base, X(23), base + K - 1], fill=INK)             # baseline
    nh = min(23.0, v["now_h"])
    i = int(nh)
    t_now = temps[i] + (temps[min(i + 1, 23)] - temps[i]) * (nh - i)
    nx, ny = (4 + nh / 23 * cw) * K, Y(t_now)
    d.rectangle([nx - K / 2, 10 * K, nx + K / 2, base], fill=INK)       # the now line
    r = 5 * K
    d.ellipse([nx - r, ny - r, nx + r, ny + r], fill=BG, outline=INK, width=2 * K)
    small = img.resize((w, h), Image.LANCZOS)
    ip = max(range(24), key=lambda j: temps[j])
    spot = (CHART[0] + ip / 23 * cw, CH_TOP + Y(temps[ip]) / K - 4, temps[ip], nx / K - 4 + CHART[0])
    _chart_cache.clear()
    _chart_cache[key] = (small, spot)
    return small, spot


def _deg(t):
    return "--°" if t is None else f"{t:.0f}°"


# one-word conditions for the narrow forecast columns
SHORT = {0: "Sunny", 1: "Sunny", 2: "Partly", 3: "Cloudy", 45: "Fog", 48: "Fog",
         51: "Drizzle", 53: "Drizzle", 55: "Drizzle", 56: "Drizzle", 57: "Drizzle",
         61: "Rain", 63: "Rain", 65: "Rain", 66: "Rain", 67: "Rain", 71: "Snow", 73: "Snow",
         75: "Snow", 77: "Snow", 80: "Showers", 81: "Showers", 82: "Showers", 85: "Snow",
         86: "Snow", 95: "Storm", 96: "Storm", 99: "Storm"}


def draw_weather(img, d):
    v = weather_view()
    with _wx_lock:
        err = _wx["error"]
        pname = (_wx["place"] or {}).get("name", "")
    x0, x1 = WL
    place = (v["place"] if v else pname) or "WEATHER"
    put(d, (x0, TOP), place.upper()[:14], font(MONO, 17), INK, "lt", track=1)
    date = v["date"] if v else time.strftime("%a %d %b").upper()
    put(d, (GR[0], TOP), date + ("  ·  OFFLINE" if v and v["stale"] else ""), font(MONO, 17), INK, "lt", track=1)
    put(d, (GR[1], TOP), time.strftime("%H:%M"), font(MONO_S, 17), INK, "rt", track=1)
    if v is None:
        put(d, (x0, 70), "Getting the weather…" if not err else "Weather offline", font(DISP_M, 22), INK, "lt")
        if err:
            for j, line in enumerate(_fit(d, err, font(MONO, 15), GR[1] - GR[0], 3)):
                put(d, (GR[0], 70 + j * 20), line, font(MONO, 15), SEC, "lt")
        return

    # now: big temperature, the AQI block beside it
    put(d, (x0 - 2, 46), _deg(v["temp"]), font(DISP_M, 88), INK, "lt", track=-5, shadow=3)
    if v["aqi"] is not None:
        name = aqi_band(v["aqi"])[0]
        num = f"{v['aqi']:.0f}"
        bw = max(84, _tw(d, num, font(DISP_B, 36), -1) + 22, _tw(d, name, font(MONO_S, 14), 1) + 16)
        bx1, by0 = x1, 50
        bx0, by1 = bx1 - bw, by0 + 86
        d.rectangle([bx0 + 4, by0 + 4, bx1 + 4, by1 + 4], fill=BLOCK_SHADOW)
        d.rectangle([bx0, by0, bx1, by1], fill=INK)
        cx = (bx0 + bx1) / 2
        put(d, (cx, by0 + 8), "AQI", font(MONO, 15), BG, "mt", track=2)
        put(d, (cx, by0 + 27), num, font(DISP_B, 36), BG, "mt", track=-1)
        put(d, (cx, by1 - 8), name, font(MONO_S, 14), BG, "md", track=1)
    put(d, (x0, 146), v["cond"], font(DISP_M, 23), INK, "lt", shadow=2)
    items = []
    for labt, val in (("HUM", f"{_num_s(v['hum'])}%"),
                      ("WIND", (_num_s(v["wind"]) + " km/h") if v["wind"] is not None else "--")):
        lw = _tw(d, labt + " ", font(MONO, 15))
        vw = _tw(d, val, font(MONO_S, 16))
        items.append((lw + vw, lambda x, labt=labt, val=val, lw=lw: (
            put(d, (x, WX_BOT), labt, font(MONO, 15), SEC, "ls"),
            put(d, (x + lw, WX_BOT), val, font(MONO_S, 16), INK, "ls"))))
    spread(d, x0, x1, WX_BOT, items)

    # today's graph
    chart, (px, py, pt, nx) = wx_chart(v)
    img.paste(chart, (CHART[0] - 4, CH_TOP - 4))
    put(d, (px, py - 8), _deg(pt), font(MONO_S, 17), INK, "ms")
    ay = WX_BOT - 6
    put(d, (nx, ay), "NOW", font(MONO_S, 15), INK, "mm")
    cw = CHART[1] - CHART[0]
    for hh, anchor in ((0, "lm"), (6, "mm"), (12, "mm"), (18, "mm"), (23, "rm")):
        hx = CHART[0] + hh / 23 * cw
        if abs(hx - nx) > 32:
            put(d, (hx, ay), f"{hh:02d}", font(MONO, 15), SEC, anchor)

    # the next three days
    colw = (FC[1] - FC[0]) / 3
    for j, day in enumerate(v["days"][:3]):
        cx = FC[0] + colw * j + colw / 2
        put(d, (cx, TOP), day["day"], font(MONO_S, 17), INK, "mt", track=2)
        _wx_paste(img, day["code"], cx, 50, 48)
        hi_s, lo_s = _deg(day["hi"]), _deg(day["lo"])
        wa = _tw(d, hi_s, font(DISP_S, 32), -1)
        wb = _tw(d, lo_s, font(DISP_M, 17))
        tx = cx - (wa + 3 + wb) / 2
        put(d, (tx, 146), hi_s, font(DISP_S, 32), INK, "ls", track=-1, shadow=2)
        put(d, (tx + wa + 3, 146), lo_s, font(DISP_M, 17), TER2, "ls")
        cond = SHORT.get(day["code"], day["cond"])
        put(d, (cx, WX_BOT), _fit(d, cond, font(MONO, 15), colw - 4)[0], font(MONO, 15), SEC, "ms")


# ---- album art -----------------------------------------------------------------
def _process_art(data):
    """Square, grayscale and contrast-stretched; sized and dithered per use."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img = ImageOps.fit(img, (256, 256), Image.LANCZOS)
    return ImageOps.autocontrast(img.convert("L"), cutoff=1)


_art_sized = {}
_PAL16 = None


def art_at(size):
    """The current album art at `size`, dithered to 16 grays like a print."""
    global _PAL16
    src = _art.get("img")
    if src is None:
        return None
    key = (_art["n"], size)                 # not id(): a new picture can reuse an old address
    if key not in _art_sized:
        if _PAL16 is None:
            _PAL16 = Image.new("P", (1, 1))
            _PAL16.putpalette([v for i in range(16) for v in (i * 17,) * 3] + [0] * 3 * 240)
        im = src.resize((size, size), Image.LANCZOS).convert("RGB")
        _art_sized.clear()
        _art_sized[key] = im.quantize(palette=_PAL16, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    return _art_sized[key]


# ---- the frame -------------------------------------------------------------------
def _stripes(img, box):
    """The design's empty-artwork pattern: thin diagonal lines."""
    x0, y0, x1, y1 = box
    tile = Image.new("L", (x1 - x0, y1 - y0), 238)
    td = ImageDraw.Draw(tile)
    n = (x1 - x0) + (y1 - y0)
    for k in range(-n, n, 7):
        td.line([k, y1 - y0, k + (y1 - y0), 0], fill=221, width=1)
    img.paste(tile, (x0, y0))


def _transport(img, kind, cx, cy, color):
    """prev / next glyphs from the design (30x26 box, shown at 20x17)."""
    def glyph(d, P, S):
        s = 20 / 30
        sh = lambda x, y: P((x - 15) * s, (y - 13) * s)
        if kind == "prev":
            d.rectangle([sh(0, 1), sh(3, 25)], fill=255)
            d.polygon([sh(17, 1), sh(17, 25), sh(4, 13)], fill=255)
            d.polygon([sh(30, 1), sh(30, 25), sh(17, 13)], fill=255)
        else:
            d.polygon([sh(0, 1), sh(0, 25), sh(13, 13)], fill=255)
            d.polygon([sh(13, 1), sh(13, 25), sh(26, 13)], fill=255)
            d.rectangle([sh(27, 1), sh(30, 25)], fill=255)
    _aa(img, cx, cy, 13, color, glyph, ("tr2", kind))


def _play_button(img, cx, cy, playing):
    """Play / pause as a bare glyph (no circle) with the design's offset
    "double layer" shadow."""
    def glyph(d, P, S):
        if playing:                                    # two bars
            for x in (-9, 3):
                d.rectangle([P(x, -13), P(x + 6, 13)], fill=255)
        else:
            d.polygon([P(-9, -14), P(-9, 14), P(14, 0)], fill=255)
    _aa(img, cx + 3, cy + 3, 18, SHADOW, glyph, ("pb", playing))
    _aa(img, cx, cy, 18, INK, glyph, ("pb", playing))


def draw_player(img, d, st):
    """Album art, and under it: progress, times, source, title, artist, buttons."""
    media, audio = st.get("media"), st.get("audio") or []
    playing = bool(media and (media["title"] or media["artist"]))
    ax, ay, asz = ART
    ax1 = ax + asz

    art = art_at(asz) if playing else None
    if art is not None:
        img.paste(art, (ax, ay))
    else:
        _stripes(img, (ax, ay, ax1, ay + asz))

    d.rectangle([ax, SCRUB_Y, ax1, SCRUB_Y + 1], fill=DIVIDER)          # progress line
    ty = SCRUB_Y + 13
    if playing:
        if media["dur"]:
            frac = max(0.0, min(1.0, media["pos"] / media["dur"]))
            if frac > 0:
                d.rectangle([ax, SCRUB_Y, ax + asz * frac, SCRUB_Y + 1], fill=INK)
            put(d, (ax, ty), _mmss(media["pos"]), font(MONO_S, 15), SEC, "lm")
            put(d, (ax1, ty), "−" + _mmss(media["dur"] - media["pos"]), font(MONO_S, 15), SEC, "rm")
        put(d, ((ax + ax1) / 2, ty), media["app"].upper()[:10], font(MONO_S, 15), SEC, "mm", track=1)
        title = media["title"] or "Unknown title"
        artist = media["artist"]
    elif audio:
        put(d, ((ax + ax1) / 2, ty), "AUDIO", font(MONO_S, 15), SEC, "mm", track=1)
        title = audio[0][0]
        artist = ", ".join(n for n, _ in audio[1:3]) or "no song info"
    else:
        put(d, ((ax + ax1) / 2, ty), "NOTHING PLAYING", font(MONO_S, 15), SEC, "mm", track=1)
        title, artist = "Nothing playing", "Play something on the PC"

    cjk = _needs_cjk(title)
    tf = font(CJKB, 22) if cjk else font(DISP_S, 24)
    for j, line in enumerate(_fit(d, title, tf, asz, 2)):
        put(d, (ax, TITLE_Y + j * 26), line, tf, INK, "lt", track=0 if cjk else -0.6, shadow=2)
    if artist:
        af = font(CJK, 17) if _needs_cjk(artist) else font(DISP_M, 18)
        put(d, (ax, CTRL_Y), _fit(d, artist, af, BTN_ZONES[0][1] - ax - 8)[0], af, INK, "lm", shadow=1)

    is_play = playing and media["status"] == "playing"
    ok = (not playing) or media.get("can_next", True)
    _transport(img, "next", BTN_X["next"], CTRL_Y, INK if ok else HAIR)
    _play_button(img, BTN_X["play"], CTRL_Y, is_play)


def _bar(d, x0, x1, y, pct):
    d.rectangle([x0, y, x1, y + 4], fill=TRACK)
    if pct:
        d.rectangle([x0, y, x0 + (x1 - x0) * max(0.0, min(100.0, pct)) / 100, y + 4], fill=INK)


def _arrow(d, x, y, down):
    d.line([x, y - 7, x, y + 7], fill=SEC, width=2)
    t = y + 7 if down else y - 7
    k = -5 if down else 5
    d.line([x - 5, t + k, x, t, x + 5, t + k], fill=SEC, width=2)


def draw_stats(img, d, sec, m):
    gpu = m.get("gpu") or {}
    title = font(MONO_S, 18)

    # FPS
    x0, y0, x1, _ = sec["fps"]
    put(d, (x0, y0), "FPS", title, INK, "lt", track=1)
    fps = m.get("fps")
    if fps is not None:
        put(d, (x0, y0 + 26), f"{fps:.0f}", font(DISP_S, 58), INK, "lt", track=-1.5, shadow=3)
    else:
        put(d, (x0, y0 + 26), "–", font(DISP_S, 58), HAIR, "lt")
        put(d, (x1, y0 + 60), "NO GAME", font(MONO_S, 15), SEC, "rm", track=1)

    # network: figures line up under the title, arrows in one column
    x0, y0, x1, _ = sec["net"]
    put(d, (x0, y0), "NET", title, SEC, "lt", track=1)
    net = m.get("net") or (None, None)
    vals = [_rate(net[0]), _rate(net[1])]
    nf = font(MONO_S, 22)
    vw = max(_tw(d, s, nf) for s in vals)
    for j, (s, down) in enumerate(zip(vals, (True, False))):
        yy = y0 + 44 + j * 30
        put(d, (x0, yy), s, nf, INK, "lm")
        _arrow(d, x0 + vw + 14, yy, down)

    def unit(box, name, model, pct, temp, details):
        x0, y0, x1, _ = box
        put(d, (x0, y0), name, title, INK, "lt", track=1)
        put(d, (x1, y0 + 2), _fit(d, model.upper(), font(MONO_S, 15), x1 - x0 - 60)[0],
            font(MONO_S, 15), SEC, "rt")
        base = y0 + 86                                   # baseline of the big number
        r = put(d, (x0, base), _num_s(pct), font(DISP_S, 60), INK, "ls", track=-1.5, shadow=3)
        put(d, (r + 3, base), "%", font(DISP_S, 26), INK, "ls", shadow=2)
        put(d, (x1, base), temp, font(DISP_M, 32), INK, "rs", shadow=2)
        _bar(d, x0, x1, base + 12, pct)
        ws = [_tw(d, t, font(MONO_S, 17)) for t in details]
        spread(d, x0, x1, base + 44, [(w, lambda x, t=t: put(d, (x, base + 44), t, font(MONO_S, 17), SEC, "lm"))
                                      for w, t in zip(ws, details)])

    unit(sec["gpu"], "GPU", GPU_NAME, gpu.get("util"), _num_s(gpu.get("temp")) + "°C",
         [_num_s(gpu.get("clock_ghz"), 2) + " GHz", _num_s(gpu.get("power")) + " W",
          f"{_num_s(gpu.get('vram_used_gb'), 1)}/{_num_s(gpu.get('vram_total_gb'))} GB"])
    unit(sec["cpu"], "CPU", CPU_NAME.replace("Core ", ""), m.get("cpu"), _num_s(m.get("cpu_temp")) + "°C",
         [_num_s(m.get("cpu_ghz"), 2) + " GHz", _num_s(m.get("cpu_power")) + " W",
          _num_s(m.get("cpu_fan")) + " RPM"])

    x0, _, x1, y1 = sec["mem"]
    put(d, (x0, y1 - 16), "MEMORY", title, INK, "ls", track=1)
    put(d, (x1, y1 - 16), f"{_num_s(m.get('ram_used_gb'), 1)} / {_num_s(m.get('ram_total_gb'), 1)} GB"
        f"   {_num_s(m.get('ram_pct'))}%", font(MONO_S, 18), INK, "rs")
    _bar(d, x0, x1, y1 - 6, m.get("ram_pct"))


_kbat = {"pct": None, "chg": False, "at": 0.0}   # the Kindle's own battery (sent with each request)


def draw_kindle_battery(img):
    """The Kindle's battery, sideways in the strip right of the X."""
    if _kbat["pct"] is None or time.time() - _kbat["at"] > 300:
        return
    pct, chg = _kbat["pct"], _kbat["chg"]
    low = pct < 15 and not chg
    fg, bg = (BG, INK) if low else (INK, BG)
    f = font(MONO_S, 15)
    txt = f"{pct}%"
    tw = int(_tw(ImageDraw.Draw(img), txt, f)) + 1
    w, h = 26 + 6 + tw + (12 if chg else 0) + 6, 24
    tile = Image.new("L", (w, h), bg)
    d = ImageDraw.Draw(tile)
    x = 3
    if chg:                                           # small bolt
        d.polygon([(x + 6, 3), (x, 13), (x + 5, 13), (x + 3, 21), (x + 10, 10), (x + 5, 10), (x + 7, 3)], fill=fg)
        x += 12
    d.rectangle([x, 6, x + 21, 17], outline=fg, width=2)  # battery outline + nub
    d.rectangle([x + 22, 9, x + 24, 14], fill=fg)
    d.rectangle([x + 3, 9, x + 3 + 15 * max(0, min(100, pct)) / 100, 14], fill=fg)
    d.text((x + 31, h / 2), txt, font=f, fill=fg, anchor="lm")
    tile = tile.rotate(90, expand=True)               # reads bottom to top
    img.paste(tile, (X_BTN[2] + 5, X_BTN[3] - tile.height))


def render(m, st):
    """m = metrics, st = music/audio state. Returns the landscape picture (mode L)."""
    base, sec = static_layer()
    img = base.copy()
    d = ImageDraw.Draw(img)
    draw_weather(img, d)
    draw_player(img, d, st)
    draw_stats(img, d, sec, m)
    draw_kindle_battery(img)
    return img


def kindle_screens(outdir):
    """The two screens the Kindle shows on its own (no PC needed), in the
    same style and turned the same way as the hub."""
    os.makedirs(outdir, exist_ok=True)
    for name, title, lines in (
            ("connecting", "Connecting to the PC…",
             ["Start LegionHub on the laptop.", "Tap X (bottom right) to go home."]),
            ("offline", "Can't reach the PC",
             ["Still trying - going home if it doesn't answer.",
              "Tap X (bottom right) to go home now."])):
        img = Image.new("L", (LW, LH), BG)
        d = ImageDraw.Draw(img)
        put(d, (L, TOP), "HUB", font(MONO_S, 12), INK, "lt", track=1.2)
        d.rectangle([L, WX_RULE, R, WX_RULE + 1], fill=INK)
        put(d, (L, 250), title, font(DISP_S, 34), INK, "lt", track=-1, shadow=2)
        for i, line in enumerate(lines):
            put(d, (L, 310 + i * 26), line, font(MONO_S, 14), SEC, "lt")
        _x_button(d)
        with open(os.path.join(outdir, f"{name}.png"), "wb") as f:
            f.write(to_png(img))


def to_png(img):
    if ROTATE == 90:
        img = img.transpose(Image.Transpose.ROTATE_90)
    elif ROTATE == 270:
        img = img.transpose(Image.Transpose.ROTATE_270)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=6)
    return buf.getvalue()


# ================================================================ sampling + frames
_frame_png = None
_frame_lock = threading.Lock()
_render_lock = threading.Lock()
_metrics = {}
_last_render_ms = 0.0
_last_frame_at = 0.0


def sample(cpu_window):
    cpu = psutil.cpu_percent(interval=cpu_window)
    try:
        freq = psutil.cpu_freq()
        cpu_ghz = freq.current / 1000 if freq else None
    except (OSError, RuntimeError):
        cpu_ghz = None
    vm = psutil.virtual_memory()
    with _gpu_lock:
        gpu = dict(_gpu)
    if time.time() - gpu.get("at", 0) > 5:
        gpu = {}
    cpu_temp, cpu_fan = read_cpu_sensors()
    return {
        "fps": current_fps(),
        "gpu": gpu,
        "cpu": cpu, "cpu_ghz": cpu_ghz, "cpu_temp": cpu_temp, "cpu_fan": cpu_fan, "cpu_power": _cpu_power(),
        "ram_pct": vm.percent, "ram_used_gb": vm.used / 1e9, "ram_total_gb": vm.total / 1e9,
        "battery": _battery(), "net": _net_rates(),
    }


class _PdhCounter:
    """One Windows performance counter read in-process through pdh.dll (no
    helper process). Used for the CPU's package power: Windows' "Energy
    Meter" exposes Intel RAPL, in milliwatts."""
    PDH_FMT_DOUBLE = 0x00000200

    class _Value(ctypes.Structure):
        _fields_ = [("CStatus", ctypes.c_ulong), ("doubleValue", ctypes.c_double)]

    def __init__(self, path):
        self.ok = False
        try:
            self.pdh = ctypes.WinDLL("pdh")
            self.q, self.c = ctypes.c_void_p(), ctypes.c_void_p()
            if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)) != 0:
                return
            if self.pdh.PdhAddEnglishCounterW(self.q, ctypes.c_wchar_p(path), None, ctypes.byref(self.c)) != 0:
                return
            self.pdh.PdhCollectQueryData(self.q)
            self.ok = True
        except (OSError, AttributeError):
            pass

    def read(self):
        if not self.ok:
            return None
        v = self._Value()
        if self.pdh.PdhCollectQueryData(self.q) != 0:
            return None
        if self.pdh.PdhGetFormattedCounterValue(self.c, self.PDH_FMT_DOUBLE, None, ctypes.byref(v)) != 0:
            return None
        return v.doubleValue


_cpu_pkg = None


def _cpu_power():
    """CPU package power in watts, or None where Windows doesn't expose it."""
    global _cpu_pkg
    if _cpu_pkg is None:
        _cpu_pkg = _PdhCounter(r"\Energy Meter(RAPL_Package0_PKG)\Power")
    mw = _cpu_pkg.read()
    return None if mw is None or mw <= 0 else mw / 1000


def _battery():
    try:
        b = psutil.sensors_battery()
        return (b.percent, bool(b.power_plugged)) if b else None
    except (OSError, RuntimeError, AttributeError):
        return None


_net_prev = {"t": None, "rx": 0, "tx": 0, "rates": None}
NET_EVERY_S = 5     # e-ink ghosts small text that changes every second


def _net_rates():
    """Download / upload bytes per second, averaged over and updated every
    NET_EVERY_S seconds, so the numbers stay still between updates."""
    try:
        c = psutil.net_io_counters()
    except (OSError, RuntimeError):
        return _net_prev["rates"]
    now, p = time.time(), _net_prev
    if p["t"] is None:
        p.update(t=now, rx=c.bytes_recv, tx=c.bytes_sent)
    elif now - p["t"] >= NET_EVERY_S:
        dt = now - p["t"]
        p["rates"] = (max(0, c.bytes_recv - p["rx"]) / dt, max(0, c.bytes_sent - p["tx"]) / dt)
        p.update(t=now, rx=c.bytes_recv, tx=c.bytes_sent)
    return p["rates"]


def snapshot_state():
    with _state_lock:
        st = dict(_state)
        st["media"] = dict(st["media"]) if st["media"] else None
        st["audio"] = list(st["audio"])
    return st


def refresh_frame():
    """Draw and store the current frame (from the latest readings)."""
    global _frame_png, _last_render_ms, _last_frame_at
    with _render_lock:
        t0 = time.time()
        png = to_png(render(dict(_metrics), snapshot_state()))
        _last_render_ms = (time.time() - t0) * 1000
    with _frame_lock:
        _frame_png = png
        _last_frame_at = time.time()


def wake_and_draw():
    """First picture after idle: draw a fresh frame before answering (music and
    GPU numbers fill in over the next couple of seconds)."""
    global _metrics
    if wake():
        _metrics = sample(0.2)
        refresh_frame()


def sampler_loop(gen):
    global _metrics
    while alive("sampler", gen):
        wait_active("sampler", gen)
        beat("sampler")
        try:
            _metrics = sample(SAMPLE_S)     # swapped in whole: never half-empty
            refresh_frame()
        except Exception as e:              # never let one bad sample kill the display
            log("sample error:", repr(e))
            time.sleep(SAMPLE_S)


# ================================================================ web server
_last_action = {"key": None, "t": 0.0}
_kindle = {"last": 0.0, "ip": None, "silent": False}


def kindle_seen(ip):
    """Called for every picture the Kindle fetches; logs connects and gaps."""
    now = time.time()
    if _kindle["silent"]:
        log(f"Kindle ({ip}) is back after {now - _kindle['last']:.0f} s without asking for a picture")
        _kindle["silent"] = False
    elif _kindle["last"] == 0:
        log(f"Kindle connected from {ip}")
    _kindle.update(last=now, ip=ip)


def kindle_watch(now):
    if _kindle["last"] and not _kindle["silent"] and now - _kindle["last"] > 8:
        _kindle["silent"] = True
        log(f"Kindle stopped asking for pictures ({now - _kindle['last']:.0f} s) - "
            "it was closed, or its Wi-Fi dropped")


def handle_tap(nx, ny):
    """A touch from the Kindle. Returns a short text reply."""
    lx, ly = native_to_land(nx, ny)
    hit = hit_test(lx, ly)
    if hit is None:
        return "none"
    if hit[0] == "exit":
        return "exit"
    now = time.time()
    if _last_action["key"] == hit[1] and now - _last_action["t"] < 0.6:
        return "ignored"                    # the Kindle reported one tap twice
    _last_action.update(key=hit[1], t=now)
    command(hit[1])
    time.sleep(0.5)                         # let the player react
    refresh_frame()
    return f"ok {hit[1]}"


class Handler(BaseHTTPRequestHandler):
    timeout = 10                             # a stuck connection can't hang a thread

    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        t0 = time.time()
        try:
            self._get()
            took = time.time() - t0
            if took > 1.5 and not self.path.startswith("/tap"):
                log(f"slow request: {self.path} took {took:.1f} s")
        except (BrokenPipeError, ConnectionError, TimeoutError):
            pass
        except Exception as e:
            log("request error:", self.path, repr(e))
            try:
                self.send_error(500)
            except OSError:
                pass

    def _get(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        if path in ("/", "/hub.png"):
            try:                                   # the Kindle's battery, if it sent it
                _kbat.update(pct=max(0, min(100, int(q["bat"][0]))), chg=q.get("chg", ["0"])[0] == "1",
                             at=time.time())
            except (KeyError, ValueError, IndexError):
                pass
            wake_and_draw()
            with _frame_lock:
                png = _frame_png
            if png is None:
                self.send_error(503, "starting")
            else:
                self._send(png, "image/png")
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    kindle_seen(self.client_address[0])
        elif path == "/health":
            self._send(b"ok\n", "text/plain")
        elif path == "/track":               # changes when the song does
            media = snapshot_state()["media"] or {}
            key = "|".join(str(media.get(k, "")) for k in ("app_id", "title", "artist"))
            self._send(f"{zlib.crc32(key.encode()) & 0xffffffff:08x}\n".encode(), "text/plain")
        elif path == "/tap":
            try:
                nx, ny = int(q["x"][0]), int(q["y"][0])
            except (KeyError, ValueError, IndexError):
                self.send_error(400)
                return
            reply = handle_tap(nx, ny)
            log(f"tap {nx},{ny} -> {reply}")
            self._send((reply + "\n").encode(), "text/plain")
        elif path == "/debug":
            st = snapshot_state()
            st["has_art"] = _art.get("img") is not None
            with _legion_lock:
                legion = dict(_legion)
            with _children_lock:
                helpers = [{"pid": p.pid, "args": os.path.basename(p.args[0]),
                            "running": p.poll() is None} for p in _children]
            now = time.time()
            body = json.dumps({
                "admin": is_admin(), "metrics": _metrics, "music": st,
                "legion_raw": legion, "fps_by_app": dict(_fps_by_app),
                "weather": {"place": _wx["place"], "error": _wx["error"],
                            "age_s": round(time.time() - _wx["at"]) if _wx["at"] else None,
                            "view": weather_view()},
                "helpers": helpers,
                "hotspot": {k: v for k, v in _hotspot.items() if k != "passphrase"},
                "threads": {k: round(now - v, 1) for k, v in _beats.items()},
                "render_ms": round(_last_render_ms, 1),
                "frame_age_s": round(now - _last_frame_at, 1),
            }, indent=2, default=str)
            self._send(body.encode(), "application/json")
        elif path == "/quit":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self.send_error(403)
                return
            self._send(b"stopping\n", "text/plain")
            threading.Thread(target=lambda: (time.sleep(0.3), cleanup(), os._exit(0)),
                             daemon=True).start()
        else:
            self.send_error(404)

    def log_message(self, *_):
        pass


# ---------------------------------------------------------------- hotspot
_hotspot = dict(state="off", ssid="", passphrase="", band="", security="", source="", clients=0,
                ours=False, error="", checked=0.0)
_hs_lock = threading.Lock()
_HS_STATES = {0: "unknown", 1: "on", 2: "off", 3: "changing"}


def _tether_manager():
    """A tethering manager for the connection Windows would share: the internet
    one if there is one, else anything hotspot-capable (Windows refuses to
    start a hotspot with nothing to share)."""
    from winrt.windows.networking.connectivity import NetworkInformation
    from winrt.windows.networking.networkoperators import \
        NetworkOperatorTetheringManager as M
    profiles = list(NetworkInformation.get_connection_profiles())
    first = NetworkInformation.get_internet_connection_profile()
    order = ([first] if first else []) + \
        sorted(profiles, key=lambda p: -int(p.get_network_connectivity_level()))
    for p in order:
        try:
            if int(M.get_tethering_capability_from_connection_profile(p)) == 0:
                return M.create_from_connection_profile(p), p.profile_name
        except Exception:                    # noqa: BLE001 - try the next one
            pass
    return None, ""


async def _hotspot_check():
    from winrt.windows.networking.networkoperators import TetheringWiFiBand as Band
    from winrt.windows.networking.networkoperators import TetheringWiFiAuthenticationKind as Auth
    m, source = _tether_manager()
    if m is None:
        raise RuntimeError("no connection Windows can share a hotspot from")
    state = int(m.tethering_operational_state)

    # What the Kindle needs: 2.4 GHz (it can't see 5 GHz) and plain WPA2 (in
    # WPA3 transition mode it keeps failing to authenticate and gets dropped).
    cfg = m.get_current_access_point_configuration()
    changed = []
    try:
        if int(cfg.band) != int(Band.TWO_POINT_FOUR_GIGAHERTZ) and cfg.is_band_supported(Band.TWO_POINT_FOUR_GIGAHERTZ):
            cfg.band = Band.TWO_POINT_FOUR_GIGAHERTZ
            changed.append("2.4 GHz")
        if int(cfg.authentication_kind) != int(Auth.WPA2) and cfg.is_authentication_kind_supported(Auth.WPA2):
            cfg.authentication_kind = Auth.WPA2
            changed.append("WPA2")
        if changed:
            await m.configure_access_point_async(cfg)
            log(f"hotspot: set to {' + '.join(changed)} for the Kindle")
            if state == 1:                              # on: restart it so the change applies
                await m.stop_tethering_async()
                state = 2
    except Exception as e:                              # noqa: BLE001
        log(f"hotspot: couldn't set {' + '.join(changed) or 'its settings'} ({e})")

    if state == 2:                                      # off -> turn it on
        r = await m.start_tethering_async()
        if int(r.status) != 0:
            msg = r.additional_error_message or f"status {int(r.status)}"
            raise RuntimeError(f"Windows wouldn't start it: {msg}")
        log(f"hotspot: started, sharing {source}")
        with _hs_lock:
            _hotspot["ours"] = True
        state = int(m.tethering_operational_state)
    cfg = m.get_current_access_point_configuration()
    with _hs_lock:
        _hotspot.update(state=_HS_STATES.get(state, str(state)), ssid=cfg.ssid,
                        passphrase=cfg.passphrase,
                        band={0: "auto", 1: "2.4 GHz", 2: "5 GHz", 3: "6 GHz"}.get(
                            int(cfg.band), str(int(cfg.band))),
                        security={0: "WPA2", 1: "WPA3 transition", 2: "WPA3"}.get(
                            int(cfg.authentication_kind), str(int(cfg.authentication_kind))),
                        source=source, clients=int(m.client_count), error="",
                        checked=time.time())
    return m


def hotspot_once():
    """Check the hotspot (starting it if needed); returns True if it's on."""
    try:
        asyncio.run(asyncio.wait_for(_hotspot_check(), 30))
    except Exception as e:                              # noqa: BLE001
        with _hs_lock:
            changed = _hotspot["error"] != str(e)
            _hotspot.update(state="off", error=str(e), checked=time.time())
        if changed:
            log(f"hotspot: {e}")
        return False
    with _hs_lock:
        return _hotspot["state"] == "on"


def hotspot_loop():
    """Keep the hotspot on: Windows turns it off after a while with nobody
    connected, and when the shared connection changes (Ethernet -> Wi-Fi)."""
    last_clients = -1
    while not _stopping:
        hotspot_once()
        with _hs_lock:
            c = _hotspot["clients"]
        if c != last_clients:
            log(f"hotspot: {c} device(s) connected")
            last_clients = c
        end = time.time() + HOTSPOT_EVERY_S
        while time.time() < end and not _stopping:
            time.sleep(0.5)


def hotspot_stop():
    """Turn the hotspot off at exit - only if this app turned it on."""
    with _hs_lock:
        if not _hotspot["ours"]:
            return
        _hotspot["ours"] = False

    def go():
        try:
            m, _ = _tether_manager()
            if m is not None:
                asyncio.run(asyncio.wait_for(m.stop_tethering_async(), 4))
        except Exception:                               # noqa: BLE001
            pass
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(5)


def firewall_rule(port, what):
    """Let the Kindle in over the hotspot, on any network type (college
    Ethernet shows up as Public). Only hotspot addresses, only this port."""
    name = f"Legion Hub - Kindle hotspot {port}"
    ps = (f"if (-not (Get-NetFirewallRule -DisplayName '{name}' -ErrorAction SilentlyContinue)) {{"
          f" try {{ New-NetFirewallRule -DisplayName '{name}' -Direction Inbound -Action Allow"
          f" -Protocol TCP -LocalPort {port} -RemoteAddress 192.168.137.0/24 -Profile Any"
          f" -ErrorAction Stop | Out-Null; 'added' }} catch {{ 'failed: ' + $_.Exception.Message }}"
          f" }} else {{ 'present' }}")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                           text=True, timeout=30, creationflags=NO_WINDOW)
        out = (r.stdout or "").strip() or (r.stderr or "").strip()[:200]
        if out != "present":
            log(f"firewall rule for {what}: {out}")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"firewall rule for {what}: failed ({e})")


# ---- the Kindle's "am I online?" check ----------------------------------------
# On joining Wi-Fi the Kindle loads a tiny Amazon page; if that fails it asks
# you to sign in and drops the network. Behind a college proxy it does fail
# (403), so the laptop answers it: a hosts-file line points the name at the
# hotspot address (the hotspot's DNS uses the hosts file) and a small server
# on port 80 returns the same page, to hotspot devices only.
CHECK_HOST = "spectrum.s3.amazonaws.com"
CHECK_PAGE = b"<html>\n<body>\n81ce4465-7167-4dcb-835b-dcc9e44c112a\n</body>\n</html>\n"
HOSTS_FILE = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "drivers", "etc", "hosts")


def hosts_entry():
    """Add '192.168.137.1 spectrum.s3.amazonaws.com' to the hosts file once."""
    try:
        with open(HOSTS_FILE, encoding="utf-8", errors="replace") as f:
            text = f.read()
        for line in text.splitlines():
            parts = line.split("#")[0].split()
            if len(parts) >= 2 and CHECK_HOST in parts[1:]:
                return                                   # already there
        with open(HOSTS_FILE, "a", encoding="utf-8") as f:
            f.write(("" if text.endswith("\n") or not text else "\n") +
                    f"{HOTSPOT_IP} {CHECK_HOST}    # Legion Hub: answers the Kindle's Wi-Fi check\n")
        subprocess.run(["ipconfig", "/flushdns"], capture_output=True, timeout=15, creationflags=NO_WINDOW)
        log(f"hosts file: {CHECK_HOST} -> {HOTSPOT_IP} (the Kindle's Wi-Fi check)")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"hosts file: couldn't add the Kindle Wi-Fi check line ({e})")


_checks = {"n": 0}


class CheckHandler(BaseHTTPRequestHandler):
    timeout = 5

    def do_GET(self):
        if not self.client_address[0].startswith("192.168.137."):
            self.send_error(404)
            return
        _checks["n"] += 1
        if _checks["n"] <= 30:                         # enough to see how often the Kindle checks
            log(f"Kindle Wi-Fi check #{_checks['n']} from {self.client_address[0]}: {self.headers.get('Host', '')}{self.path[:60]}")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(CHECK_PAGE)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(CHECK_PAGE)

    def log_message(self, *_):
        pass


def check_server():
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", 80), CheckHandler)
    except OSError as e:
        log(f"Kindle Wi-Fi check: port 80 unavailable ({e}) - the Kindle may ask to sign in")
        return
    srv.serve_forever()


def kindle_check_setup():
    hosts_entry()
    firewall_rule(80, "the Kindle's Wi-Fi check")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    if "--make-screens" in sys.argv:          # used when installing khub on the Kindle
        kindle_screens(sys.argv[sys.argv.index("--make-screens") + 1])
        return
    if ELEVATE and not is_admin():
        print("Asking for Administrator (needed for CPU temp/fan and FPS)...")
        if elevate():
            return                         # the elevated copy takes over
        print("Admin declined - CPU temp/fan and FPS will be blank.\n")

    try:
        os.replace(LOG_FILE, LOG_FILE + ".old")   # keep the previous run's log
    except OSError:
        pass
    log(f"LEGION 7i HUB starting (admin={is_admin()})")
    kill_strays()
    try:
        ThreadingHTTPServer.request_queue_size = 16
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        print(f"\nPort {PORT} is already in use - is the hub (or an old monitor) already running?")
        cleanup()
        if getattr(sys, "frozen", False):
            input("Press Enter to close.")
        return

    for name, fn in (("gpu", gpu_loop), ("legion", legion_loop), ("fps", fps_loop),
                     ("media", media_loop), ("audio", audio_loop)):
        start_loop(name, fn)
    threading.Thread(target=resolve_apps, daemon=True).start()
    threading.Thread(target=weather_loop, daemon=True).start()
    global _metrics
    psutil.cpu_percent(interval=None)      # prime the CPU counter
    _metrics = sample(0.3)
    static_layer()
    refresh_frame()                        # serve a frame straight away
    start_loop("sampler", sampler_loop)
    threading.Thread(target=watchdog, daemon=True).start()

    hs_on = False
    if HOTSPOT:
        if is_admin():
            threading.Thread(target=firewall_rule, args=(PORT, "the hub"), daemon=True).start()
            threading.Thread(target=kindle_check_setup, daemon=True).start()
            threading.Thread(target=check_server, daemon=True).start()
        hs_on = hotspot_once()             # first check now, so it can be printed
        threading.Thread(target=hotspot_loop, daemon=True).start()

    ip = lan_ip()
    print(f"\nPreview        : http://127.0.0.1:{PORT}/hub.png")
    if HOTSPOT:
        with _hs_lock:
            h = dict(_hotspot)
        if hs_on:
            print(f"Kindle Wi-Fi   : join hotspot \"{h['ssid']}\"  password: {h['passphrase']}")
            print(f"                 (the Kindle finds the PC at {HOTSPOT_IP} on it)")
        else:
            print(f"Hotspot        : OFF - {h['error']}")
            print("                 Turn on Mobile hotspot in Windows Settings, or keep both")
            print(f"                 on the same Wi-Fi (this PC is {ip} there).")
    elif ip != EXPECTED_IP:
        print(f"\n  NOTE: this PC's IP is {ip}, not {EXPECTED_IP} - update")
        print("  PC_IP at the top of khub.sh on the Kindle to match.")
    print("\nClose this window to stop - every helper stops with it.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()


if __name__ == "__main__":
    main()
