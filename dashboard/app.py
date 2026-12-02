import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

# Network Endpoints
AMT_IP = os.getenv("AMT_IP")
PROXMOX_IP = os.getenv("PROXMOX_IP")
VM_IP = os.getenv("VM_IP")

# Display Names
AMT_NAME = os.getenv("AMT_NAME", "P510 Remote")
PROXMOX_NAME = os.getenv("PROXMOX_NAME", "Prox04")
VM_NAME = os.getenv("VM_NAME", "Workstation VM")
GREETING_NAME = os.getenv("GREETING_NAME", "there")

# AMT credentials (password comes from .env via compose, never hardcoded)
AMT_USER = os.getenv("AMT_USER", "admin")
AMT_PASS = os.getenv("AMT_PASS", "")
AMT_TIMEOUT = 30  # seconds; AMT can answer slowly right after a power change

# Proxmox API (clean shutdown/reboot). Token format: user@realm!tokenid=secret, from .env
PVE_NODE = os.getenv("PVE_NODE", "prox04")
PVE_TOKEN = os.getenv("PVE_TOKEN", "")
PVE_TIMEOUT = 15  # seconds
PVE_ACTIONS = {"pve-shutdown": "shutdown", "pve-reboot": "reboot"}

# keep-awake tag on the managed VM
KEEP_AWAKE_TAG = "keep-awake"
VM_SSH_USER = os.getenv("VM_SSH_USER", "")
if VM_SSH_USER and not re.fullmatch(r"[A-Za-z0-9_.-]+", VM_SSH_USER):
    raise SystemExit("VM_SSH_USER may only contain letters, digits, _ . -")

VMID = os.getenv("VMID", "261")
if not VMID.isdigit():
    raise SystemExit("VMID must be a number")

# Only these hosts may be pinged; anything else gets a 404
ALLOWED_TARGETS = {ip for ip in (AMT_IP, PROXMOX_IP, VM_IP) if ip}

# Button action -> meshcmd amtpower flag
POWER_FLAGS = {"poweron": "--poweron", "poweroff": "--poweroff", "reset": "--reset"}
POWER_DONE = {
    "poweron": "Power on sent. The P510 is starting.",
    "poweroff": "Hard power off sent. The P510 is cutting power.",
    "reset": "Hard reset sent. The P510 is restarting.",
}

# AMT rejects a second power change while the first is still running
power_lock = threading.Lock()

# Internal tracking for dynamic uptimes
# vibe: in-memory and per-process; resets when the container restarts
target_uptime = {}

@app.route("/")
def index():
    return render_template(
        "index.html",
        proxmox=PROXMOX_IP,
        vm=VM_IP,
        amt=AMT_IP,
        amt_name=AMT_NAME,
        proxmox_name=PROXMOX_NAME,
        vm_name=VM_NAME,
        greeting_name=GREETING_NAME,
        keep_vmid=VMID,
        ssh_cmd=(f"ssh {VM_SSH_USER + '@' if VM_SSH_USER else ''}{VM_IP}" if VM_IP else "")
    )

@app.get("/healthz")
def healthz():
    return jsonify(ok=True)

@app.post("/api/power/<action>")
def power(action):
    flag = POWER_FLAGS.get(action)
    if flag is None:
        return jsonify(ok=False, msg="Invalid action"), 400

    # A cross-site form or link cannot set this header, so it blocks drive-by power commands
    if request.headers.get("X-Requested-With") != "dashboard":
        return jsonify(ok=False, msg="Forbidden"), 403

    if not (AMT_IP and AMT_PASS):
        return jsonify(ok=False, msg="AMT_IP or AMT_PASS is not configured"), 500

    if not power_lock.acquire(blocking=False):
        return jsonify(ok=False, msg="Another power command is still running. Wait a moment."), 409

    try:
        # vibe: the password is visible in this container's process list while meshcmd runs
        cmd = ["meshcmd", "amtpower", "--host", AMT_IP, "--user", AMT_USER, "--pass", AMT_PASS, flag]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=AMT_TIMEOUT)
    except FileNotFoundError:
        return jsonify(ok=False, msg="meshcmd is not installed in this container"), 500
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, msg=f"AMT did not answer within {AMT_TIMEOUT}s. Check the P510 network link."), 504
    finally:
        power_lock.release()

    out = ((result.stdout or "") + (result.stderr or "")).strip()
    print(f"power {action}: rc={result.returncode} out={out!r}", flush=True)
    # meshcmd can print "Error, status 400" and still exit 0, so check the text too
    if result.returncode != 0 or "error" in out.lower():
        return jsonify(ok=False, msg=f"Command failed: {out or 'no output'}"), 502
    return jsonify(ok=True, msg=POWER_DONE[action])

def pve_request(method, path, form=None, timeout=PVE_TIMEOUT):
    """Call the Proxmox API with the dashboard token. Returns (status, parsed JSON or None)."""
    req = urllib.request.Request(
        f"https://{PROXMOX_IP}:8006/api2/json{path}",
        data=urllib.parse.urlencode(form).encode() if form is not None else None,
        headers={"Authorization": f"PVEAPIToken={PVE_TOKEN}"},
        method=method,
    )
    # vibe: Proxmox uses a self-signed cert and we skip verification; fine on this LAN, pin the fingerprint if it ever matters
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        body = resp.read()
        return resp.status, (json.loads(body) if body else None)

def pve_fail(e, label, perm_hint):
    """Turn a Proxmox API error into a JSON reply for the browser."""
    if isinstance(e, urllib.error.HTTPError):
        print(f"{label}: HTTP {e.code}", flush=True)
        hint = f" {perm_hint}" if e.code in (401, 403) else ""
        return jsonify(ok=False, msg=f"Proxmox could not complete the request (HTTP {e.code}).{hint}"), 502
    print(f"{label}: {e!r}", flush=True)
    return jsonify(ok=False, msg=f"Could not reach Prox04. Check that it is powered on and connected to the network, then try again."), 504

def node_path():
    return urllib.parse.quote(PVE_NODE)

def parse_tags(raw):
    return [t for t in re.split(r"[;, ]+", raw or "") if t]

def keep_awake_path():
    return f"/nodes/{node_path()}/qemu/{VMID}/config"

@app.post("/api/pve/<action>")
def pve_power(action):
    command = PVE_ACTIONS.get(action)
    if command is None:
        return jsonify(ok=False, msg="Invalid action"), 400

    if request.headers.get("X-Requested-With") != "dashboard":
        return jsonify(ok=False, msg="Forbidden"), 403

    if not (PROXMOX_IP and PVE_TOKEN):
        return jsonify(ok=False, msg="PVE_TOKEN is not set in .env. Create the Proxmox API token first."), 500

    if not power_lock.acquire(blocking=False):
        return jsonify(ok=False, msg="Another power command is still running. Wait a moment."), 409

    try:
        status, _ = pve_request("POST", f"/nodes/{node_path()}/status", {"command": command})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return pve_fail(e, f"pve {action}", f"Check the token and its Sys.PowerMgmt permission on /nodes/{PVE_NODE}.")
    finally:
        power_lock.release()

    print(f"pve {action}: HTTP {status}", flush=True)
    return jsonify(ok=True, msg=f"Clean {command} sent to {PVE_NODE}. VMs stop first, so this can take a few minutes.")

STATE_DIR = os.getenv("STATE_DIR", "/state")

@app.get("/api/orchestrator")
def orchestrator_state():
    """Read-only view of the orchestrator's last-run.json (mounted read-only)."""
    try:
        with open(os.path.join(STATE_DIR, "last-run.json")) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return jsonify(available=False)
    return jsonify(available=True, **data)

@app.get("/api/keep-awake")
def keep_awake_state():
    # Always answers 200 so the page can poll quietly; "available" says whether Proxmox answered
    if not (PROXMOX_IP and PVE_TOKEN):
        return jsonify(available=False, msg="PVE_TOKEN is not set in .env")
    try:
        _, data = pve_request("GET", keep_awake_path(), timeout=5)
    except urllib.error.HTTPError as e:
        hint = f"No permission to read VM {VMID}" if e.code in (401, 403) else f"Proxmox answered HTTP {e.code}"
        return jsonify(available=False, msg=hint)
    except (urllib.error.URLError, TimeoutError, OSError):
        return jsonify(available=False, msg=f"{PVE_NODE} is not reachable (is it powered on?)")
    cfg = (data or {}).get("data") or {}
    return jsonify(available=True, on=KEEP_AWAKE_TAG in parse_tags(cfg.get("tags")))

@app.post("/api/keep-awake/<state>")
def keep_awake_set(state):
    if state not in ("on", "off"):
        return jsonify(ok=False, msg="Invalid state"), 400

    if request.headers.get("X-Requested-With") != "dashboard":
        return jsonify(ok=False, msg="Forbidden"), 403

    if not (PROXMOX_IP and PVE_TOKEN):
        return jsonify(ok=False, msg="PVE_TOKEN is not set in .env"), 500

    want_on = state == "on"
    perm_hint = f"The token needs VM.Audit and VM.Config.Options on /vms/{VMID}."
    try:
        _, data = pve_request("GET", keep_awake_path())
        cfg = (data or {}).get("data") or {}
        tags = parse_tags(cfg.get("tags"))
        if (KEEP_AWAKE_TAG in tags) == want_on:
            return jsonify(ok=True, on=want_on, msg=f"keep-awake is already {state}.")

        new_tags = [t for t in tags if t != KEEP_AWAKE_TAG] + ([KEEP_AWAKE_TAG] if want_on else [])
        form = {"digest": cfg["digest"]} if cfg.get("digest") else {}  # refuse if the config changed since we read it
        if new_tags:
            form["tags"] = ";".join(new_tags)
        else:
            form["delete"] = "tags"
        pve_request("PUT", keep_awake_path(), form)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return pve_fail(e, f"keep-awake {state}", perm_hint)

    print(f"keep-awake {state}: tags now {new_tags}", flush=True)
    return jsonify(ok=True, on=want_on, msg=f"keep-awake is now {state}.")

# ---- Snapshots: restore points on the VM, managed through the Proxmox API ----
SNAP_PREFIX = "dash-"
SNAP_SAFETY = "dash-before-restore"  # automatic copy taken before every restore; overwritten each time
SNAP_MAX = 5                         # user snapshots; the safety copy is a separate, reserved slot
SNAP_WAIT = 120                      # seconds to wait for a Proxmox task before answering "still running"
SNAP_NAME_RE = re.compile(r"dash-[A-Za-z0-9-]{1,60}")
SNAP_PERM_HINT = f"The token needs VM.Audit, VM.Snapshot, VM.Snapshot.Rollback and VM.PowerMgmt on /vms/{VMID}."
snap_lock = threading.Lock()

def snap_path(suffix=""):
    return f"/nodes/{node_path()}/qemu/{VMID}/snapshot{suffix}"

def list_snaps():
    """Only snapshots made by this dashboard (dash-*), newest first. Snapshots made by hand are never touched."""
    _, data = pve_request("GET", snap_path(), timeout=8)
    items = [x for x in ((data or {}).get("data") or []) if str(x.get("name", "")).startswith(SNAP_PREFIX)]
    return sorted(items, key=lambda x: x.get("snaptime", 0), reverse=True)

def wait_task(upid):
    """Poll a Proxmox task. Returns (True, '') on success, (False, reason) on failure, (None, '') if still running or unknown."""
    path = f"/nodes/{node_path()}/tasks/{urllib.parse.quote(upid, safe='')}/status"
    deadline = time.time() + SNAP_WAIT
    while time.time() < deadline:
        try:
            _, data = pve_request("GET", path, timeout=8)
        except (urllib.error.URLError, TimeoutError, OSError):
            return None, ""
        d = (data or {}).get("data") or {}
        if d.get("status") == "stopped":
            ex = str(d.get("exitstatus", ""))
            ok = ex == "OK" or ex.startswith("WARNINGS")
            return ok, ("" if ok else ex)
        time.sleep(1)
    return None, ""

def run_task(method, path, form=None):
    _, data = pve_request(method, path, form)
    upid = (data or {}).get("data")
    if isinstance(upid, str) and upid.startswith("UPID:"):
        return wait_task(upid)
    return True, ""

def snap_precheck():
    if request.headers.get("X-Requested-With") != "dashboard":
        return jsonify(ok=False, msg="Forbidden"), 403
    if not (PROXMOX_IP and PVE_TOKEN):
        return jsonify(ok=False, msg="PVE_TOKEN is not set in .env"), 500
    return None

def snap_result(done, why, ok_msg, label):
    state = "ok" if done else ("still running" if done is None else f"failed: {why}")
    print(f"{label}: {state}", flush=True)
    if done:
        return jsonify(ok=True, msg=ok_msg)
    if done is None:
        return jsonify(ok=True, msg="Still running in Proxmox. The list updates when it finishes.")
    return jsonify(ok=False, msg=f"Proxmox could not finish: {why}"), 502

@app.get("/api/snapshots")
def snapshots_list():
    # Always answers 200 so the page can poll quietly; "available" says whether Proxmox answered
    if not (PROXMOX_IP and PVE_TOKEN):
        return jsonify(available=False, msg="PVE_TOKEN is not set in .env")
    try:
        snaps = list_snaps()
    except urllib.error.HTTPError as e:
        hint = f"No permission to list snapshots of VM {VMID}" if e.code in (401, 403) else f"Proxmox answered HTTP {e.code}"
        return jsonify(available=False, msg=hint)
    except (urllib.error.URLError, TimeoutError, OSError):
        return jsonify(available=False, msg=f"{PVE_NODE} is not reachable (is it powered on?)")
    items = [
        {"name": x["name"], "label": (x.get("description") or "").strip() or x["name"],
         "time": x.get("snaptime") or None, "auto": x["name"] == SNAP_SAFETY}
        for x in snaps
    ]
    return jsonify(available=True, max=SNAP_MAX, used=sum(1 for i in items if not i["auto"]), snapshots=items)

@app.post("/api/snapshots")
def snapshot_take():
    bad = snap_precheck()
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    label = re.sub(r"[\x00-\x1f\x7f\s]+", " ", str(body.get("label", ""))).strip()[:40]
    if not snap_lock.acquire(blocking=False):
        return jsonify(ok=False, msg="Another snapshot action is still running. Wait a moment."), 409
    try:
        existing = list_snaps()
        if len([x for x in existing if x["name"] != SNAP_SAFETY]) >= SNAP_MAX:
            return jsonify(ok=False, msg=f"All {SNAP_MAX} slots are used. Delete one first."), 409
        name = base = SNAP_PREFIX + time.strftime("%Y%m%d-%H%M%S")
        taken = {x["name"] for x in existing}
        n = 1
        while name in taken:  # two snapshots in the same second
            n += 1
            name = f"{base}-{n}"
        desc = label or time.strftime("Snapshot %d %b %H:%M")
        done, why = run_task("POST", snap_path(), {"snapname": name, "description": desc, "vmstate": "0"})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return pve_fail(e, "snapshot take", SNAP_PERM_HINT)
    finally:
        snap_lock.release()
    return snap_result(done, why, "Snapshot taken.", "snapshot take")

@app.post("/api/snapshots/<name>/delete")
def snapshot_delete(name):
    bad = snap_precheck()
    if bad:
        return bad
    if not SNAP_NAME_RE.fullmatch(name):
        return jsonify(ok=False, msg="Invalid snapshot name"), 400
    if not snap_lock.acquire(blocking=False):
        return jsonify(ok=False, msg="Another snapshot action is still running. Wait a moment."), 409
    try:
        if name not in {x["name"] for x in list_snaps()}:
            return jsonify(ok=False, msg="Snapshot not found"), 404
        done, why = run_task("DELETE", snap_path(f"/{name}"))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return pve_fail(e, "snapshot delete", SNAP_PERM_HINT)
    finally:
        snap_lock.release()
    return snap_result(done, why, "Snapshot deleted.", "snapshot delete")

@app.post("/api/snapshots/<name>/restore")
def snapshot_restore(name):
    bad = snap_precheck()
    if bad:
        return bad
    if not SNAP_NAME_RE.fullmatch(name):
        return jsonify(ok=False, msg="Invalid snapshot name"), 400
    body = request.get_json(silent=True) or {}
    if str(body.get("confirm", "")).strip().lower() != "restore":
        return jsonify(ok=False, msg="Type restore to confirm."), 400
    if not snap_lock.acquire(blocking=False):
        return jsonify(ok=False, msg="Another snapshot action is still running. Wait a moment."), 409
    if not power_lock.acquire(blocking=False):
        snap_lock.release()
        return jsonify(ok=False, msg="A power command is still running. Wait a moment."), 409
    try:
        snaps = {x["name"]: x for x in list_snaps()}
        target = snaps.get(name)
        if target is None:
            return jsonify(ok=False, msg="Snapshot not found"), 404
        label = (target.get("description") or "").strip() or name
        if name != SNAP_SAFETY:
            # undo point: replace the old safety copy with the current state, and stop if that fails
            if SNAP_SAFETY in snaps:
                done, why = run_task("DELETE", snap_path(f"/{SNAP_SAFETY}"))
                if done is not True:
                    return jsonify(ok=False, msg=f"Could not clear the old safety copy, so nothing was restored. {why}".strip()), 502
            done, why = run_task("POST", snap_path(), {"snapname": SNAP_SAFETY, "description": f"Automatic copy taken before restoring {label}"[:80], "vmstate": "0"})
            if done is not True:
                return jsonify(ok=False, msg=f"Could not take the safety copy, so nothing was restored. {why}".strip()), 502
        done, why = run_task("POST", snap_path(f"/{name}/rollback"), {"start": "1"})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return pve_fail(e, "snapshot restore", SNAP_PERM_HINT)
    finally:
        power_lock.release()
        snap_lock.release()
    tail = "" if name == SNAP_SAFETY else " The state before the restore is saved as the automatic safety copy."
    return snap_result(done, why, f"Restored to {label}. The VM is starting.{tail}", "snapshot restore")

@app.get("/api/ping/<ip>")
def ping_target(ip):
    if ip not in ALLOWED_TARGETS:
        return jsonify(ok=False, msg="Unknown target"), 404

    result = subprocess.run(["ping", "-c", "1", "-W", "1", ip], stdout=subprocess.DEVNULL)
    is_up = (result.returncode == 0)

    current_time = time.time()

    if is_up:
        if target_uptime.get(ip) is None:
            target_uptime[ip] = current_time
        uptime_seconds = int(current_time - target_uptime[ip])
    else:
        target_uptime[ip] = None
        uptime_seconds = 0

    return jsonify({"up": is_up, "uptime": uptime_seconds})

if __name__ == "__main__":
    # vibe: Flask dev server is fine for one LAN user; switch to waitress if it ever faces more
    app.run(host="0.0.0.0", port=5000)
