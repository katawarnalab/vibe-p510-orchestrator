# P510 Orchestrator

Controls a Lenovo P510 Proxmox host (`prox04`, managed VM `261`): turns it off automatically when idle, backs up dirty VM state to `pbs01`, and provides a web panel for manual power, keep-awake, and VM snapshots.

## For humans

- **Web UI:** `https://p510.example.com` (LAN-only, port `5000`).
- **Auto-power rules:**
  - `keep-awake` ON + idle 12 h → removes `keep-awake`.
  - `keep-awake` OFF + idle 6 h → warns logged-in users (`wall`), waits 10 min, backs up to `pbs01` if dirty, shuts down cleanly.
  - Nightly `01:15` → if dirty, wakes via AMT (if off), backs up to `pbs01`, shuts back down.
- **Safety:** Orchestrator never hard-cuts power. Hard OFF / Hard RESET in the web UI require typing confirmation when `prox04` or VM `261` is online.
- **Quick start (dry-run default):**
  ```bash
  mkdir -p state ssh && sudo chown 1000:1000 state ssh
  cp config.env.example config.env   # fill IPs, names, thresholds (non-secret)
  cp .env.example .env               # chmod 600; fill secrets only
  docker compose pull && docker compose up -d
  ```
- **Update one service without resetting idle timers (prod pulls prebuilt GHCR images):**
  - Dashboard only: `docker compose pull p510-dashboard && docker compose up -d --no-deps p510-dashboard`
  - Orchestrator only: `docker compose pull p510-prox04-orchestrator && docker compose up -d --no-deps p510-prox04-orchestrator`

---

## For robots / LLMs (caveman spec)

Read before edit. Truth date: `2026-12-02` (`Asia/Jakarta`).

### 1. Shape
- 1 repo, 1 `compose.yaml`, **2 containers**:
  1. `p510-prox04-orchestrator` (`orchestrator/orchestrator.py`): background Python 3.13 stdlib loop + `meshcmd`. Non-root `orch` (uid 1000). `cap_drop: [ALL]`. Network: `backend` only. No port. Mounts `./state:/state` (rw) + `./ssh:/ssh:ro`.
  2. `p510-dashboard` (`dashboard/app.py` + `dashboard/templates/index.html`): Flask 3.1.3 UI + `meshcmd` + `iputils-ping`. `cap_drop: [ALL]`, `cap_add: [NET_RAW]` (for ICMP ping). Port `5000:5000`. Networks: `frontend`, `backend`. Mounts `./state:/state:ro` (**never** mount `./ssh`).
- Both images copy `/opt/meshcmd/bin/meshcmd` from pinned `boxcutter/meshcmd@sha256:9980fd5f9b80369f33561988a6ba0c18b989fa8708adbb73c7820868d6d85fdc` into `python:3.13-slim`.
- Extra files NOT baked into images (blocked by `orchestrator/.dockerignore`):
  - `orchestrator/vm/p510-idle-check`: forced-command script installed on VM 261 for user `p510watch` (`status` / `warn`).
  - `orchestrator/checks/test_orchestrator.py`: stdlib `unittest` suite (5 tests, fakes `pve`/`amt`/`ssh_run`).

### 2. Build & check (dev host)
- **NEVER** `docker compose up` on a dev host when real `.env` or `ssh/` present (acts on live `prox04`/AMT).
- Unit checks (run from repo root):
  ```bash
  python3 -m unittest discover -s orchestrator/checks -v
  ```
- Validate compose + build both images using placeholders:
  ```bash
  docker compose --env-file .env.example config --quiet
  docker compose --env-file .env.example build
  ```
- External Docker networks required on host before `up`: `frontend`, `backend` (`docker network create frontend && docker network create backend`).

### 3. Knobs (`config.env` + `.env`)
Config is split into two files so agents can read/edit non-secret host config while staying blind to secrets, and bare `docker compose up -d` still works:

- **`config.env`** *(non-secret, agent-readable, gitignored; template `config.env.example`)* — loaded via `env_file: [config.env]` on both services:
  - `TZ` (`Asia/Jakarta`), `AMT_IP`, `AMT_USER` (`admin`), `AMT_NAME`, `PROXMOX_IP`, `PROXMOX_NAME`, `PVE_NODE` (`prox04`), `VM_IP`, `VMID` (`261`), `VM_NAME`, `GREETING_NAME`, `VM_SSH_USER`.
  - Orchestrator settings: `DRY_RUN` (`1` = dry-run, `0` = live), `BACKUP_STORAGE` (`pbs01`), `SSH_USER` (empty = skip guest SSH check), `NIGHTLY` (`01:15`), `TAG_IDLE_H` (`12`), `SHUTDOWN_IDLE_H` (`6`), `IDLE_CPU_PCT` (`5`), `IDLE_NET_KBPS` (`50`), `IDLE_DISK_KBPS` (`200`), `IDLE_LOAD` (`0.5`).
- **`.env`** *(secrets ONLY, `mode 600`, gitignored; template `.env.example`)* — interpolated selectively in `compose.yaml` so each container sees only its own `PVE_TOKEN`:
  - `P510_AMT_PASSWORD` (**secret, required**): Intel AMT password (visible in container `ps` while `meshcmd` runs).
  - `ORCH_PVE_TOKEN` (**secret, required**): Proxmox token for orchestrator (VM status, tags, vzdump backup, clean node shutdown).
  - `PVE_TOKEN` (**secret, optional**): Proxmox token for dashboard (clean shutdown/reboot, `keep-awake`, VM snapshots/rollback).
  - *(To roll back an image, pin a `sha-...` or `v*` tag directly on `image:` in `compose.yaml`.)*

### 4. Fixed constants in `orchestrator/orchestrator.py` (not env knobs)
- `FAST_SEC=60` (poll tick), `DECIDE_SEC=900` (15-min busy/idle window), `WARN_MIN=10` (wall warning), `SSH_IDLE_MIN=15` (tty activity), `NIGHTLY_WINDOW_MIN=120`, `BACKUP_WAIT_MIN=180`, `WAKE_BOOT_WAIT_MIN=15`, `VM_BOOT_WAIT_MIN=10`, `OFF_WAIT_MIN=10`, `AMT_POLL_SEC=600` (10-min AMT query cache).
- `STATE_DIR="/state"`, `SSH_KEY="/ssh/id_ed25519"`, `SSH_KNOWN_HOSTS="/ssh/known_hosts"`, `BACKUP_STORAGE="pbs01"`, `KEEP_TAG="keep-awake"`.

### 5. Orchestrator invariants (do not break)
- Counter reset (reboot/negative delta in Proxmox net/disk counters) → treat window as **busy**, never idle.
- Guest SSH session with `sessions > 0` and `min_idle_s is None` (VS Code Remote-SSH, `ssh -T`, agents) → treat as **busy**.
- `wait_task()` catches `PveError` inside poll loop and keeps polling until `BACKUP_WAIT_MIN` deadline.
- `finish_shutdown()` re-checks `shutdown_blocked()` right before Proxmox shutdown POST; if any backup/task still active, abort shutdown.
- Heartbeat: `publish()` updates `/state/last-run.json` inside backup wait (`True`) and shutdown wait (`node_reachable()`) so Docker healthcheck (`mtime < 300s`) stays green.
- Unknown `meshcmd` AMT state string logged once per process; nightly unknown branch obeys `AMT_POLL_SEC` (no 60 s hammering).
- Restarting orchestrator resets in-memory idle clocks (fails safe: shuts down later, never earlier).

### 6. Dashboard routes & UI invariants (`dashboard/app.py` + `templates/index.html`)
- `GET /` (HTML UI), `GET /healthz` (`{"ok":true}`), `GET /api/status` (ICMP ping AMT/Prox04/VM + uptime), `GET /api/orchestrator` (reads `/state/last-run.json`), `GET /api/keep-awake`, `POST /api/keep-awake`, `GET /api/snapshots`, `POST /api/snapshots`, `POST /api/snapshots/<name>/restore`, `POST /api/snapshots/<name>/delete`, `POST /api/power/<poweron|poweroff|reset>`, `POST /api/pve/<pve-shutdown|pve-reboot>`.
- All write POST routes require header `X-Requested-With: dashboard`.
- Snapshot restore requires `{"confirm":"restore"}` and auto-creates reserved `dash-before-restore` safety copy first (aborts restore if safety copy fails).
- Hard OFF / Hard RESET warn if `keep-awake` is ON and require typed phrase (`hard off` / `reset`) when `prox04` or VM `261` is online.
- `pending` state persists in `sessionStorage` with timeout cap (5 min on `hard-stop`) so reload/tab switch keeps boot/shutdown feedback without sticking forever.

### 7. Secrets, state & prod deploy boundary
- Local-only (gitignored, never commit): `.env` (`mode 600`), `config.env`, `ssh/` (`id_ed25519` `mode 600`, `known_hosts`), `state/` (`orchestrator.log`, `orchestrator-state.json`, `last-run.json`).
- Branches: `dev` = active dev branch; `main` = locked prod release.
- Images published by `.github/workflows/build.yml` on push to `main` (or `v*` tag / manual dispatch) after `orchestrator/checks/` passes:
  - `ghcr.io/katawarnalab/vibe-p510-orchestrator:latest`
  - `ghcr.io/katawarnalab/vibe-p510-dashboard:latest`
- Prod host: needs only `compose.yaml`, `.env`, `ssh/`, `state/` — no source files, no `checks/`, no local builds.
- Known open prod hardening note: `:5000` has no built-in login — place behind SSO forward-auth (e.g. Authentik on your reverse proxy) and restrict `:5000` on the prod host firewall to the reverse proxy IP only (do **not** bind `127.0.0.1:5000` when the reverse proxy is on another host).
