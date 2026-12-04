"""HDMI dropout logger: Shield -> Denon -> AWOL projector.

Runs two watchers side by side, timestamped from the same clock:
  * Denon: polls the AVR's telnet control port every few seconds and writes a line
    whenever the input/output video signal, audio signal or power state changes.
  * Shield: streams `adb logcat` over the network and keeps the system log.

Lines that mark an HDMI event (hotplug, CEC standby, audio route change, Denon
signal change) are also copied to events-YYYY-MM-DD.log together with the Denon's
last known state, so a dropout can be read in one place.

Logs live in /logs, one file per day per source, pruned after KEEP_DAYS.
"""
import datetime
import os
import re
import socket
import subprocess
import threading
import time

DENON = os.environ.get("DENON_IP", "192.168.1.93")
SHIELD = os.environ.get("SHIELD_IP", "192.168.1.162")
POLL = float(os.environ.get("DENON_POLL_SECONDS", "3"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))
LOGDIR = "/logs"

DENON_QUERIES = ["PW?", "SI?", "SSINFSIGRES ?", "SSINFSIGHDR ?", "SSINFAISSIG ?", "SSINFAISFSV ?"]
DENON_KEEP = ("PW", "SI", "SSINFSIGRES", "SSINFSIGHDR", "SSINFAIS")

# Shield log noise that repeats every few seconds and says nothing about HDMI.
SHIELD_DROP = re.compile(r"hdcp up|snet_event|netstats_|auditd|am_pss|chatty|am_meminfo")
# Shield log lines worth flagging as HDMI events.
SHIELD_EVENT = re.compile(
    r"INITIATED_BY_HOTPLUG|<Standby>|Going to sleep|Waking up|stream_devices_changed"
    r"|Display device changed|HDMI_PLUGGED|<Routing Change>|<Set Stream Path>"
    r"|SecureHdcp_GetCurrentLevel: cur: 0x0[0-3]|wm_(pause|resume)_activity"
)

lock = threading.Lock()
denon_state = "unknown"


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
        if name.endswith(".log") and os.path.getmtime(path) < cutoff:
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
            if SHIELD_EVENT.search(line):
                event("shield", line)
        proc.wait()
        write("shield", f"logcat ended (exit {proc.returncode}), reconnecting")
        time.sleep(10)


def prune_loop():
    while True:
        prune()
        time.sleep(6 * 3600)


if __name__ == "__main__":
    os.makedirs(LOGDIR, exist_ok=True)
    write("events", f"logger started (denon {DENON}, shield {SHIELD})")
    for target in (denon_loop, shield_loop, prune_loop):
        threading.Thread(target=target, daemon=True).start()
    while True:
        time.sleep(3600)
