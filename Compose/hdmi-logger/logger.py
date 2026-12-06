"""HDMI dropout logger: Shield -> Denon -> AWOL projector.

Runs two watchers side by side, timestamped from the same clock:
  * Denon: polls the AVR's telnet control port every few seconds and writes a line
    whenever the input/output video signal, audio signal or power state changes.
  * Shield: streams `adb logcat` over the network and keeps the system log.

Lines that mark an HDMI event (hotplug, CEC standby, audio route change, Denon
signal change) are also copied to events-YYYY-MM-DD.log together with the Denon's
last known state, so a dropout can be read in one place.

Logs live in /logs, one file per day per source, pruned after KEEP_DAYS.

A small HTTP API on port 8095 serves today's summary for the Homepage dashboard:
  GET /status -> minutes watched, dropouts while playing, last dropout, live signal
  GET /events -> the last 30 lines of today's events log (plain text)
"""
import datetime
import json
import os
import re
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DENON = os.environ.get("DENON_IP", "192.168.1.93")
SHIELD = os.environ.get("SHIELD_IP", "192.168.1.162")
POLL = float(os.environ.get("DENON_POLL_SECONDS", "1.5"))
API_PORT = int(os.environ.get("API_PORT", "8095"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))
LOGDIR = "/logs"

DENON_QUERIES = ["PW?", "SI?", "SSINFSIGRES ?", "SSINFSIGHDR ?", "SSINFAISSIG ?", "SSINFAISFSV ?"]
DENON_KEEP = ("PW", "SI", "SSINFSIGRES", "SSINFSIGHDR", "SSINFAIS")

# Shield log noise that repeats every few seconds and says nothing about HDMI.
SHIELD_DROP = re.compile(r"hdcp up|snet_event|netstats_|auditd|am_pss|chatty|am_meminfo")
# Shield log lines worth flagging as HDMI events.
SHIELD_EVENT = re.compile(
    r"hotplug: display 0 connected|INITIATED_BY_HOTPLUG|<Standby>|Going to sleep|Waking up|stream_devices_changed"
    r"|Display device changed|HDMI_PLUGGED|<Routing Change>|<Set Stream Path>"
    r"|SecureHdcp_GetCurrentLevel: cur: 0x0[0-3]|wm_(pause|resume)_activity"
)

# The Shield's hardware composer logs this the instant the HDMI connect line drops.
HPD_LOST = re.compile(r"hwcomposer.*hotplug: display 0 connected = 0")
PLAYBACK = re.compile(r"DeviceControlManagerService.*onPlaybackStateChanged.*state=(\d+)")
NOW_PLAYING = re.compile(r"NowPlayingMediaController \{packageName = ([\w.]+), state = (\d+)")
APP_NAMES = {"com.netflix.ninja": "Netflix", "com.plexapp.android": "Plex",
             "com.google.android.youtube.tv": "YouTube", "com.amazon.amazonvideo.livingroom": "Prime Video",
             "com.disney.disneyplus": "Disney+", "com.hbo.hbonow": "Max", "com.tubitv": "Tubi"}

lock = threading.Lock()
denon_state = "unknown"

# Today's counters, saved to /logs/stats-YYYY-MM-DD.json so a restart keeps them.
stats_lock = threading.Lock()
stats = {}
play = {"state": 0, "updated": 0.0, "app": None}
shield_awake = {"awake": True, "changed": 0.0}


def stats_path(day):
    return os.path.join(LOGDIR, f"stats-{day}.json")


def load_stats(day):
    try:
        with open(stats_path(day)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"date": day, "watch_seconds": 0, "drops_playing": 0, "drops_idle": 0,
                "denon_signal_changes": 0, "last_drop": None, "last_drop_app": None}


def today_stats():
    """Return today's stats, rolling over at midnight. Caller holds stats_lock."""
    global stats
    day = f"{now():%Y-%m-%d}"
    if stats.get("date") != day:
        stats = load_stats(day)
    return stats


def save_stats():
    with stats_lock:
        s = dict(today_stats())
    tmp = stats_path(s["date"]) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, stats_path(s["date"]))


def is_playing():
    return play["state"] == 3 and time.time() - play["updated"] < 30


def now():
    return datetime.datetime.now()


def write(kind, line):
    stamp = now()
    path = os.path.join(LOGDIR, f"{kind}-{stamp:%Y-%m-%d}.log")
    with lock, open(path, "a") as f:
        f.write(f"{stamp:%Y-%m-%d %H:%M:%S.%f}"[:-3] + f"  {line}\n")


def event(source, line):
    write("events", f"[{source}] {line}    || denon: {denon_state}")


def prune():
    cutoff = time.time() - KEEP_DAYS * 86400
    for name in os.listdir(LOGDIR):
        path = os.path.join(LOGDIR, name)
        if name.endswith((".log", ".json")) and os.path.getmtime(path) < cutoff:
            os.remove(path)


def denon_poll():
    s = socket.create_connection((DENON, 23), 3)
    try:
        for q in DENON_QUERIES:
            s.sendall((q + "\r").encode())
            time.sleep(0.15)
        time.sleep(0.4)
        s.settimeout(0.6)
        out = b""
        try:
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                out += chunk
        except socket.timeout:
            pass
    finally:
        s.close()
    lines = {l.strip() for l in out.decode(errors="replace").split("\r") if l.startswith(DENON_KEEP)}
    return " | ".join(sorted(lines)) or "no reply"


def denon_loop():
    global denon_state
    last = None
    while True:
        try:
            state = denon_poll()
        except OSError as e:
            state = f"unreachable ({type(e).__name__})"
        if state != last:
            denon_state = state
            write("denon", state)
            if last is not None:
                event("denon", "signal/state changed")
                with stats_lock:
                    today_stats()["denon_signal_changes"] += 1
            last = state
        time.sleep(POLL)


def shield_loop():
    target = f"{SHIELD}:5555"
    while True:
        subprocess.run(["adb", "connect", target], capture_output=True, timeout=20)
        devices = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
        if f"{target}\tdevice" not in devices:
            write("shield", f"adb not ready: {devices.strip().splitlines()[-1] if devices.strip() else 'none'}"
                  " (Network debugging off, Shield asleep, or prompt not yet approved)")
            time.sleep(60)
            continue
        write("shield", "adb connected, streaming logcat")
        # -T 1: start from now instead of replaying the whole buffer on every reconnect.
        proc = subprocess.Popen(
            ["adb", "-s", target, "logcat", "-v", "time", "-T", "1", "-b", "main", "-b", "system", "-b", "events"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line or SHIELD_DROP.search(line):
                continue
            write("shield", line)
            track_shield(line)
            if SHIELD_EVENT.search(line):
                event("shield", line)
        proc.wait()
        write("shield", f"logcat ended (exit {proc.returncode}), reconnecting")
        time.sleep(10)


def track_shield(line):
    m = PLAYBACK.search(line)
    if m:
        play["state"], play["updated"] = int(m.group(1)), time.time()
    m = NOW_PLAYING.search(line)
    if m:
        play["app"] = APP_NAMES.get(m.group(1), m.group(1))
    if "Going to sleep" in line:
        shield_awake.update(awake=False, changed=time.time())
    elif "Waking up" in line:
        shield_awake.update(awake=True, changed=time.time())
    if HPD_LOST.search(line):
        # A disconnect right after the Shield was told to sleep is the projector turning off.
        if not shield_awake["awake"] and time.time() - shield_awake["changed"] < 120:
            event("shield", "HDMI disconnect during standby (not counted)")
            return
        playing = is_playing()
        with stats_lock:
            s = today_stats()
            if playing:
                s["drops_playing"] += 1
                s["last_drop"] = f"{now():%Y-%m-%d %H:%M:%S}"
                s["last_drop_app"] = play["app"]
            else:
                s["drops_idle"] += 1
        event("shield", "*** DROPOUT: HDMI connection lost " + (f"while playing {play['app']}" if playing else "(not playing)"))
        save_stats()


def watch_loop():
    tick, last_save = 5, time.time()
    while True:
        time.sleep(tick)
        if is_playing():
            with stats_lock:
                today_stats()["watch_seconds"] += tick
        if time.time() - last_save > 60:
            save_stats()
            last_save = time.time()


def short(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def signal_summary():
    parts = dict(p.split(" ", 1) for p in denon_state.split(" | ") if " " in p)
    res = re.findall(r"SSINFSIGRES ([IO])(\S+)", denon_state)
    io = {k: v for k, v in res}
    hdr = re.findall(r"SSINFSIGHDR ([IO])(\S+)", denon_state)
    hdr_in = next((v for k, v in hdr if k == "I"), "---")
    rate = parts.get("SSINFAISFSV", "?")
    if not io:
        return "Denon unreachable" if "unreachable" in denon_state else "unknown"
    s = f"{io.get('I', '?')} → {io.get('O', '?')}"
    if hdr_in.strip("-"):
        s += f" {hdr_in}"
    return s + (" · no audio" if rate == "NON" else f" · {rate}")


def status():
    with stats_lock:
        s = dict(today_stats())
    watch = s["watch_seconds"]
    if s["last_drop"]:
        ago = time.time() - datetime.datetime.strptime(s["last_drop"], "%Y-%m-%d %H:%M:%S").timestamp()
        last = f"{s['last_drop'][11:16]} ({short(ago)} ago)"
        if s["last_drop_app"]:
            last += f" · {s['last_drop_app']}"
    else:
        last = "none today"
    per_hour = s["drops_playing"] / (watch / 3600) if watch >= 600 else None
    return {
        "date": s["date"],
        "watched": short(watch),
        "watch_minutes": round(watch / 60),
        "drops": s["drops_playing"],
        "drops_idle": s["drops_idle"],
        "drops_per_hour": round(per_hour, 2) if per_hour is not None else None,
        "last_drop": last,
        "signal": signal_summary(),
        "playing": f"{play['app']}" if is_playing() and play["app"] else ("playing" if is_playing() else "idle"),
        "shield": "awake" if shield_awake["awake"] else "asleep",
        "denon_signal_changes": s["denon_signal_changes"],
    }


class Api(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/status"):
            body, ctype = json.dumps(status()).encode(), "application/json"
        elif self.path.startswith("/events"):
            path = os.path.join(LOGDIR, f"events-{now():%Y-%m-%d}.log")
            try:
                with open(path) as f:
                    body = "".join(f.readlines()[-30:]).encode()
            except OSError:
                body = b"no events yet today\n"
            ctype = "text/plain; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def api_loop():
    ThreadingHTTPServer(("0.0.0.0", API_PORT), Api).serve_forever()


def prune_loop():
    while True:
        prune()
        time.sleep(6 * 3600)


if __name__ == "__main__":
    os.makedirs(LOGDIR, exist_ok=True)
    write("events", f"logger started (denon {DENON}, shield {SHIELD})")
    with stats_lock:
        today_stats()
    for target in (denon_loop, shield_loop, watch_loop, api_loop, prune_loop):
        threading.Thread(target=target, daemon=True).start()
    while True:
        time.sleep(3600)
