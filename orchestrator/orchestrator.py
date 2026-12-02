#!/usr/bin/env python3
"""p510-prox04-orchestrator: keeps the P510 (prox04) off when the VM is idle.

Rules (all times are idle time; any busy tick resets the chain):
  keep-awake tag on  + idle TAG_IDLE_H     -> remove the tag
  tag off            + idle SHUTDOWN_IDLE_H -> warn, back up to PBS if dirty, clean shutdown
Nightly at NIGHTLY: off and dirty -> wake, back up, shut down; on and dirty -> back up live.
DRY_RUN is on unless DRY_RUN=0: reads are real, every change is only logged.
"""
import json
import logging
import logging.handlers
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def env_num(name, default, cast=float):
    try:
        return cast(os.getenv(name, default))
    except ValueError:
        raise SystemExit(f"{name} must be a number")


# --- config -----------------------------------------------------------------
DRY_RUN = os.getenv("DRY_RUN", "1") != "0"
PVE_IP = os.getenv("PROXMOX_IP", "")
PVE_NODE = os.getenv("PVE_NODE", "prox04")
PVE_TOKEN = os.getenv("PVE_TOKEN", "")
VMID = os.getenv("VMID", "261")
if not VMID.isdigit():
    raise SystemExit("VMID must be a number")
VM_IP = os.getenv("VM_IP", "")
BACKUP_STORAGE = os.getenv("BACKUP_STORAGE", "pbs01")
AMT_IP = os.getenv("AMT_IP", "")
AMT_USER = os.getenv("AMT_USER", "admin")
AMT_PASS = os.getenv("AMT_PASS", "")
KEEP_TAG = "keep-awake"

STATE_DIR = "/state"
SSH_USER = os.getenv("SSH_USER", "")
SSH_KEY = "/ssh/id_ed25519"
SSH_KNOWN_HOSTS = "/ssh/known_hosts"

TAG_IDLE_H = env_num("TAG_IDLE_H", "12")            # idle hours before keep-awake is removed
SHUTDOWN_IDLE_H = env_num("SHUTDOWN_IDLE_H", "6")   # idle hours (after the tag is gone) before shutdown
DECIDE_SEC = 900  # busy/idle decision every 15 min
FAST_SEC = 60  # sampling / state tick
WARN_MIN = 10  # wall warning before shutdown
NIGHTLY = os.getenv("NIGHTLY", "01:15")
NIGHTLY_WINDOW_MIN = 120
IDLE_CPU_PCT = env_num("IDLE_CPU_PCT", "5")         # window-average VM CPU above this = busy
IDLE_NET_KBPS = env_num("IDLE_NET_KBPS", "50")      # in+out KiB/s above this = busy
IDLE_DISK_KBPS = env_num("IDLE_DISK_KBPS", "200")   # read+write KiB/s above this = busy
IDLE_LOAD = env_num("IDLE_LOAD", "0.5")             # in-guest 15-min load at/above this = busy
SSH_IDLE_MIN = 15  # a tty touched within this many minutes = typing
BACKUP_WAIT_MIN = 180
WAKE_BOOT_WAIT_MIN = 15
VM_BOOT_WAIT_MIN = 10
OFF_WAIT_MIN = 10
AMT_POLL_SEC = 600  # at most one AMT state query per 10 min while the node is unreachable

STATE_FILE = os.path.join(STATE_DIR, "orchestrator-state.json")
LAST_RUN = os.path.join(STATE_DIR, "last-run.json")
LOG_FILE = os.path.join(STATE_DIR, "orchestrator.log")

log = logging.getLogger("orch")


def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    try:
        fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3)
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError as e:
        log.warning("cannot write %s (%s); logging to stdout only", LOG_FILE, e)


def act(msg):
    """Prefix for changes: logs the dry-run marker, returns True when we may really change something."""
    if DRY_RUN:
        log.info("[DRY-RUN] would %s", msg)
        return False
    log.info("%s", msg)
    return True


# --- state ------------------------------------------------------------------
state = {
    "last_busy_at": None,      # last busy sample outside an orchestrator wake
    "last_backup_at": None,    # ctime of the newest pbs01 backup of the VM
    "nightly_done": None,      # YYYY-MM-DD
    "wake": None,              # {started, up_at, backup_done, reason} while we run a wake session
    "dry_tag_removed": False,  # dry-run only: pretend the tag is gone so the chain can be observed
    "dry_logged": False,       # dry-run only: shutdown already logged for this idle spell
    "last_event": "",
    "last_error": "",
}
# in-memory only: a restart conservatively restarts the idle clocks
mem = {"idle_since": None, "warned_at": None, "samples": [], "last_decide": 0.0,
       "amt_state": "unknown", "amt_at": 0.0, "node_on_prev": None, "last_metrics": {},
       "amt_unmatched": set()}


def load_state():
    try:
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    except (OSError, ValueError):
        pass


def write_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("cannot write %s: %s", path, e)


def save_state():
    write_json(STATE_FILE, state)


def event(msg):
    state["last_event"] = f"{time.strftime('%Y-%m-%d %H:%M')} {msg}"


def error(msg):
    log.error("%s", msg)
    state["last_error"] = f"{time.strftime('%Y-%m-%d %H:%M')} {msg}"


# --- Proxmox ----------------------------------------------------------------
class PveError(Exception):
    pass


def pve(method, path, form=None, timeout=20):
    req = urllib.request.Request(
        f"https://{PVE_IP}:8006/api2/json{path}",
        data=urllib.parse.urlencode(form).encode() if form is not None else None,
        headers={"Authorization": f"PVEAPIToken={PVE_TOKEN}"},
        method=method,
    )
    ctx = ssl.create_default_context()
    ctx.check_hostname = False   # self-signed Proxmox cert on the LAN
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
            return (json.loads(body) or {}).get("data") if body else None
    except urllib.error.HTTPError as e:
        raise PveError(f"{method} {path}: HTTP {e.code} {e.reason}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PveError(f"{method} {path}: {e}")


def n(path):
    return f"/nodes/{urllib.parse.quote(PVE_NODE)}{path}"


def node_reachable():
    try:
        with socket.create_connection((PVE_IP, 8006), timeout=3):
            return True
    except OSError:
        return False


def vm_status():
    return pve("GET", n(f"/qemu/{VMID}/status/current"))


def active_tasks():
    return pve("GET", n("/tasks?source=active")) or []


def get_tags():
    cfg = pve("GET", n(f"/qemu/{VMID}/config"))
    return [t for t in re.split(r"[;, ]+", cfg.get("tags") or "") if t], cfg.get("digest")


def keep_awake_effective():
    """Tag present on the VM, ignoring the tag in dry-run once the chain 'removed' it."""
    tags, _ = get_tags()
    on = KEEP_TAG in tags
    if not on:
        state["dry_tag_removed"] = False
    return on and not (DRY_RUN and state["dry_tag_removed"])


def remove_tag():
    tags, digest = get_tags()
    if KEEP_TAG not in tags:
        return
    rest = [t for t in tags if t != KEEP_TAG]
    if not act(f"remove tag '{KEEP_TAG}' from VM {VMID}"):
        state["dry_tag_removed"] = True
        return
    form = {"digest": digest}
    if rest:
        form["tags"] = ";".join(rest)
    else:
        form["delete"] = "tags"
    pve("PUT", n(f"/qemu/{VMID}/config"), form)


def wait_task(upid, max_min):
    path = n(f"/tasks/{urllib.parse.quote(upid, safe='')}/status")
    end = time.time() + max_min * 60
    while time.time() < end:
        publish(time.time(), True)
        try:
            st = pve("GET", path)
        except PveError as e:
            log.warning("task poll failed: %s", e)
        else:
            if st and st.get("status") == "stopped":
                return st.get("exitstatus", "")
        time.sleep(15)
    return None


def latest_backup_ts():
    items = pve("GET", n(f"/storage/{urllib.parse.quote(BACKUP_STORAGE)}/content?content=backup&vmid={VMID}")) or []
    ts = [i.get("ctime", 0) for i in items]
    return max(ts) if ts else None


def run_backup(reason):
    """Back up the VM to PBS. True on success. Never raises."""
    if not act(f"back up VM {VMID} to {BACKUP_STORAGE} ({reason})"):
        return True
    try:
        upid = pve("POST", n("/vzdump"), {"vmid": VMID, "storage": BACKUP_STORAGE, "mode": "snapshot"})
        exitstatus = wait_task(upid, BACKUP_WAIT_MIN)
    except PveError as e:
        error(f"backup could not start: {e}")
        return False
    if exitstatus == "OK":
        state["last_backup_at"] = time.time()
        event(f"backup OK ({reason})")
        log.info("backup finished OK")
        return True
    error(f"backup failed or timed out (exitstatus={exitstatus})")
    return False


# --- AMT --------------------------------------------------------------------
def amt(flag=None):
    cmd = ["meshcmd", "amtpower", "--host", AMT_IP, "--user", AMT_USER, "--pass", AMT_PASS]
    if flag:
        cmd.append(flag)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    text = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or re.search(r"error", text, re.I):
        return None, text
    return text, ""


def amt_state(force=False):
    """'on', 'off' or 'unknown'. Rate-limited because AMT answers slowly."""
    if not force and time.time() - mem["amt_at"] < AMT_POLL_SEC:
        return mem["amt_state"]
    text, why = amt()
    mem["amt_at"] = time.time()
    s = "unknown"
    if text:
        m = re.search(r"power state:\s*(.+)", text, re.I)
        val = (m.group(1) if m else "").strip().lower()
        if val in ("on", "powered on", "s0"):
            s = "on"
        elif val in ("soft off", "off", "hard off", "s5"):
            s = "off"
        elif text not in mem["amt_unmatched"]:
            mem["amt_unmatched"].add(text)
            log.warning("unrecognized AMT state output: %r", text)
    else:
        log.warning("AMT state query failed: %s", why)
    mem["amt_state"] = s
    return s


# --- guest checks over SSH (restricted key, forced command) -------------------
def ssh_enabled():
    return bool(SSH_USER) and os.path.exists(SSH_KEY)


def ssh_run(command):
    cmd = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", f"UserKnownHostsFile={SSH_KNOWN_HOSTS}", "-o", "ConnectTimeout=8",
           f"{SSH_USER}@{VM_IP}", command]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip()[:200]
    return r.stdout.strip(), ""


def guest_status():
    """Parse 'sessions=N min_idle_s=S load15=L'. None if the check failed."""
    out, why = ssh_run("status")
    if out is None:
        log.warning("guest check failed: %s", why)
        return None
    kv = dict(p.split("=", 1) for p in out.split() if "=" in p)
    try:
        idle = kv.get("min_idle_s", "-")
        return {"sessions": int(kv["sessions"]),
                "min_idle_s": None if idle == "-" else int(idle),
                "load15": float(kv["load15"])}
    except (KeyError, ValueError):
        log.warning("guest check gave unexpected output: %r", out)
        return None


def guest_typing(g):
    return g["sessions"] > 0 and (g["min_idle_s"] is None or g["min_idle_s"] < SSH_IDLE_MIN * 60)


# --- sampling and busy/idle ----------------------------------------------------
def sample_vm():
    """One VM sample per fast tick. Returns the VM status dict or None."""
    try:
        st = vm_status()
    except PveError as e:
        log.warning("VM sample failed: %s", e)
        return None
    mem["samples"].append({"t": time.time(), "running": st.get("status") == "running",
                           "cpu": st.get("cpu", 0.0) or 0.0,
                           "net": (st.get("netin", 0) or 0) + (st.get("netout", 0) or 0),
                           "disk": (st.get("diskread", 0) or 0) + (st.get("diskwrite", 0) or 0),
                           "mem": st.get("mem", 0), "maxmem": st.get("maxmem", 0)})
    mem["samples"] = mem["samples"][-(DECIDE_SEC // FAST_SEC + 2):]
    return st


def window_metrics():
    """Averages over the sample window, or None if there is not enough data."""
    s = mem["samples"]
    if len(s) < 2:
        return None
    dt = s[-1]["t"] - s[0]["t"]
    if dt < 30:
        return None
    net = s[-1]["net"] - s[0]["net"]
    disk = s[-1]["disk"] - s[0]["disk"]
    if net < 0 or disk < 0:   # counters reset: the VM restarted inside the window
        return {"restarted": True}
    return {"cpu_pct": 100 * sum(x["cpu"] for x in s) / len(s),
            "net_kbps": net / 1024 / dt, "disk_kbps": disk / 1024 / dt,
            "running": s[-1]["running"], "mem_pct": (100 * s[-1]["mem"] / s[-1]["maxmem"]) if s[-1]["maxmem"] else 0,
            "window_s": int(dt)}


def evaluate():
    """Returns (busy, reasons): busy True/False, or None when we cannot tell."""
    m = window_metrics()
    if m is None:
        return None, ["not enough samples yet"]
    if m.get("restarted"):
        return True, ["VM restarted during the window"]
    mem["last_metrics"] = dict(m)
    if not m["running"]:
        return False, ["VM is not running"]
    why = []
    if m["cpu_pct"] > IDLE_CPU_PCT:
        why.append(f"cpu {m['cpu_pct']:.1f}% > {IDLE_CPU_PCT:g}%")
    if m["net_kbps"] > IDLE_NET_KBPS:
        why.append(f"net {m['net_kbps']:.0f} KiB/s > {IDLE_NET_KBPS:g}")
    if m["disk_kbps"] > IDLE_DISK_KBPS:
        why.append(f"disk {m['disk_kbps']:.0f} KiB/s > {IDLE_DISK_KBPS:g}")
    if ssh_enabled():
        g = guest_status()
        if g is None:
            return None, ["guest check failed"]
        mem["last_metrics"].update(sessions=g["sessions"], load15=g["load15"], min_idle_s=g["min_idle_s"])
        if guest_typing(g):
            idle = g["min_idle_s"]
            why.append("SSH session without TTY idle data" if idle is None else f"typing {idle // 60} min ago")
        if g["load15"] >= IDLE_LOAD:
            why.append(f"load15 {g['load15']:.2f} >= {IDLE_LOAD:g}")
    log.info("window %ds: cpu %.1f%% net %.0f KiB/s disk %.0f KiB/s ram %.0f%%%s -> %s",
             m["window_s"], m["cpu_pct"], m["net_kbps"], m["disk_kbps"], m["mem_pct"],
             (f" sessions {g['sessions']} load15 {g['load15']:.2f}" if ssh_enabled() else " (no guest check)"),
             "BUSY: " + ", ".join(why) if why else "idle")
    return bool(why), why


def is_dirty():
    b, k = state["last_busy_at"], state["last_backup_at"]
    return bool(b) and (not k or b > k)


def refresh_backup_ts():
    try:
        ts = latest_backup_ts()
    except PveError as e:
        log.warning("cannot read backups on %s: %s", BACKUP_STORAGE, e)
        return
    if ts:
        state["last_backup_at"] = ts


# --- shutdown flow --------------------------------------------------------------
def shutdown_blocked():
    """Reason string if we must not shut down right now, else ''."""
    try:
        tasks = active_tasks()
    except PveError as e:
        return f"cannot list tasks ({e})"
    if tasks:
        return "task running: " + ", ".join(sorted({t.get("type", "?") for t in tasks}))
    return ""


def begin_shutdown():
    if DRY_RUN and state["dry_logged"]:
        return  # already reported for this idle spell
    why = shutdown_blocked()
    if why:
        log.info("shutdown deferred: %s", why)
        return
    if keep_awake_effective():
        log.info("shutdown cancelled: keep-awake tag is back on")
        mem["idle_since"] = None
        return
    if ssh_enabled() and mem["samples"] and mem["samples"][-1]["running"]:
        if act(f"send wall warning, then wait {WARN_MIN:g} min"):
            out, why = ssh_run("warn")
            if out is None:
                log.warning("wall warning failed: %s", why)
        mem["warned_at"] = time.time()
        return
    finish_shutdown()


def finish_shutdown():
    mem["warned_at"] = None
    if DRY_RUN:
        if not state["dry_logged"]:
            if is_dirty():
                run_backup("dirty before shutdown")
            act("clean shutdown of prox04 and confirm off via AMT")
            event("DRY-RUN: would shut down")
            state["dry_logged"] = True
        return
    if is_dirty() and not run_backup("dirty before shutdown"):
        log.warning("backup failed; still dirty for the nightly retry")
    why = shutdown_blocked()
    if why:
        log.info("shutdown deferred: %s", why)
        return
    try:
        pve("POST", n("/status"), {"command": "shutdown"})
    except PveError as e:
        error(f"shutdown request failed: {e}")
        return
    log.info("shutdown requested; waiting for AMT to report off")
    end = time.time() + OFF_WAIT_MIN * 60
    while time.time() < end:
        publish(time.time(), node_reachable())
        time.sleep(30)
        if not node_reachable() and amt_state(force=True) == "off":
            event("prox04 shut down (idle)")
            log.info("prox04 is off")
            mem["idle_since"] = None
            state["wake"] = None
            return
    error("shutdown requested but prox04 is not confirmed off; leaving it alone (no hard-off from here)")


# --- decisions -------------------------------------------------------------------
def decide(now):
    """Every DECIDE_SEC while prox04 is on (outside a wake session)."""
    busy, why = evaluate()
    if busy is None:
        log.warning("cannot tell busy/idle (%s); holding and restarting the idle clock", "; ".join(why))
        mem["idle_since"] = None
        return
    if busy:
        state["last_busy_at"] = now
        if mem["idle_since"] is not None:
            log.info("busy again, idle clock reset")
        mem["idle_since"] = None
        mem["warned_at"] = None
        state["dry_tag_removed"] = False
        state["dry_logged"] = False
        return
    if mem["idle_since"] is None:
        mem["idle_since"] = now
    idle_h = (now - mem["idle_since"]) / 3600
    try:
        tag = keep_awake_effective()
    except PveError as e:
        log.warning("cannot read tags: %s", e)
        return
    if tag:
        log.info("idle %.1f h, keep-awake on: tag removal at %.0f h", idle_h, TAG_IDLE_H)
        if idle_h >= TAG_IDLE_H:
            try:
                remove_tag()
            except PveError as e:
                error(f"cannot remove tag: {e}")
                return
            log.info("keep-awake removed after %.1f h idle; shutdown clock restarts now", idle_h)
            event(f"keep-awake removed after {idle_h:.1f} h idle")
            mem["idle_since"] = now  # the shutdown clock starts fresh
        return
    log.info("idle %.1f h, no keep-awake: shutdown at %.0f h", idle_h, SHUTDOWN_IDLE_H)
    if idle_h >= SHUTDOWN_IDLE_H and not mem["warned_at"]:
        refresh_backup_ts()
        begin_shutdown()


def warned_tick(now):
    """Fast tick after the wall warning: recheck, then shut down or cancel."""
    if now - mem["warned_at"] < WARN_MIN * 60:
        return
    g = guest_status() if ssh_enabled() else {"sessions": 0, "min_idle_s": None, "load15": 0.0}
    if g is None or guest_typing(g) or g["load15"] >= IDLE_LOAD or keep_awake_effective():
        log.info("shutdown cancelled after warning (activity, tag or guest check failed)")
        state["last_busy_at"] = now if g and guest_typing(g) else state["last_busy_at"]
        mem["idle_since"] = None
        mem["warned_at"] = None
        return
    why = shutdown_blocked()
    if why:
        log.info("shutdown deferred: %s", why)
        return
    refresh_backup_ts()
    finish_shutdown()


# --- wake session (nightly backup of a machine that was off) ---------------------------
def wake_tick(now):
    w = state["wake"]
    if not node_reachable():
        if now - w["started"] > WAKE_BOOT_WAIT_MIN * 60 and not w.get("up_at"):
            error("wake failed: prox04 did not come up; clearing the wake session")
            state["wake"] = None
        return
    if not w.get("up_at"):
        w["up_at"] = now
        log.info("wake: prox04 is up")
    try:
        st = vm_status()
    except PveError as e:
        log.warning("wake: VM status failed: %s", e)
        return
    if st.get("status") != "running":
        if now - w["up_at"] > VM_BOOT_WAIT_MIN * 60:
            error("wake: VM did not start; shutting prox04 down again")
        else:
            return
    if ssh_enabled():
        g = guest_status()
        if g and g["sessions"] > 0:
            log.info("wake: user logged in, handing over to the normal watcher; marking dirty")
            state["last_busy_at"] = now
            state["wake"] = None
            return
    if not w.get("backup_done"):
        if run_backup("nightly after wake"):
            w["backup_done"] = True
        else:
            w["backup_done"] = True  # one try per wake; still dirty so the next night retries
        return
    why = shutdown_blocked()
    if why:
        log.info("wake: shutdown deferred: %s", why)
        return
    finish_shutdown()
    if DRY_RUN:
        state["wake"] = None


def nightly(now, node_on):
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    try:
        hh, mm = (int(x) for x in NIGHTLY.split(":"))
    except ValueError:
        raise SystemExit("NIGHTLY must look like 01:15")
    start = time.mktime(lt[:3] + (hh, mm, 0) + lt[6:])
    if state["nightly_done"] == today or not (start <= now < start + NIGHTLY_WINDOW_MIN * 60):
        return
    refresh_backup_ts()
    dirty = is_dirty()
    log.info("nightly: prox04 %s, %s", "on" if node_on else "off/unreachable", "dirty" if dirty else "clean")
    if node_on:
        if dirty:
            run_backup("nightly, live")
        state["nightly_done"] = today
    else:
        s = amt_state()
        if s == "off" and dirty:
            if act("wake prox04 via AMT for the nightly backup"):
                text, why = amt("--poweron")
                if text is None:
                    error(f"AMT power on failed: {why}")
                    return
                state["wake"] = {"started": now, "up_at": None, "backup_done": False}
                event("nightly wake")
            state["nightly_done"] = today
        elif s == "off":
            state["nightly_done"] = today
        else:
            error("nightly: cannot tell whether prox04 is off; doing nothing")
    save_state()


# --- publish -------------------------------------------------------------------------
def publish(now, node_on):
    idle_since = mem["idle_since"]
    tag_on = None
    if node_on:
        try:
            tag_on = keep_awake_effective()
        except PveError:
            pass
    tag_at = shut_at = None
    if idle_since and tag_on is True:
        tag_at = idle_since + TAG_IDLE_H * 3600
        shut_at = tag_at + SHUTDOWN_IDLE_H * 3600
    elif idle_since and tag_on is False:
        shut_at = idle_since + SHUTDOWN_IDLE_H * 3600
    write_json(LAST_RUN, {
        "updated": now, "dry_run": DRY_RUN, "node": "on" if node_on else (mem["amt_state"] if mem["amt_state"] in ("off", "unknown") else "unknown"),
        "keep_awake": tag_on, "idle_since": idle_since, "tag_removal_at": tag_at, "shutdown_at": shut_at,
        "warned": bool(mem["warned_at"]), "dirty": is_dirty(), "last_backup_at": state["last_backup_at"],
        "wake": bool(state["wake"]), "last_event": state["last_event"], "last_error": state["last_error"],
        "metrics": mem["last_metrics"], "ssh_check": ssh_enabled(),
    })


def tick():
    now = time.time()
    node_on = node_reachable()
    if node_on and not mem["node_on_prev"]:
        mem["last_decide"] = now  # first decision after a full window
        if mem["node_on_prev"] is False and not state["wake"]:
            log.info("prox04 came on outside an orchestrator wake")
    if not node_on and mem["node_on_prev"]:
        log.info("prox04 went off")
        mem.update(idle_since=None, warned_at=None, samples=[], last_metrics={})
        state["dry_tag_removed"] = False
        state["dry_logged"] = False
        state["wake"] = None
    mem["node_on_prev"] = node_on
    if not node_on:
        if not state["wake"]:
            amt_state()
    else:
        mem["amt_state"] = "on"
        try:
            if state["wake"]:
                sample_vm()
                wake_tick(now)
            else:
                sample_vm()
                if mem["warned_at"]:
                    warned_tick(now)
                elif now - mem["last_decide"] >= DECIDE_SEC:
                    mem["last_decide"] = now
                    decide(now)
        except PveError as e:
            error(str(e))
    if state["wake"] and not node_on:
        wake_tick(now)
    nightly(now, node_on)
    publish(time.time(), node_on)
    save_state()


def main():
    setup_logging()
    if not PVE_TOKEN:
        raise SystemExit("PVE_TOKEN is empty; set ORCH_PVE_TOKEN in .env")
    load_state()
    mem["last_decide"] = time.time()
    log.info("p510-prox04-orchestrator starting: %s; tag removal after %g h idle, shutdown after %g h more; nightly %s; guest check %s",
             "DRY-RUN (no changes)" if DRY_RUN else "LIVE", TAG_IDLE_H, SHUTDOWN_IDLE_H, NIGHTLY,
             "on" if ssh_enabled() else "off (API signals only)")
    while True:
        try:
            tick()
        except Exception as e:  # keep the loop alive; the next tick retries
            error(f"tick failed: {e!r}")
        time.sleep(FAST_SEC)


if __name__ == "__main__":
    main()
