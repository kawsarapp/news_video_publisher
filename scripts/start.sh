#!/usr/bin/env bash
set -euo pipefail

# One-command Linux / macOS / WSL2 launcher: starts DDEV, syncs DB port, migrates DB, starts services.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -x ".venv/bin/nvp" ]; then
  echo "[INFO] Running first-time setup..."
  ./scripts/setup.sh
fi

if command -v ddev >/dev/null 2>&1; then
  echo "[INFO] Starting DDEV (PostgreSQL 16 + Redis 7)..."
  ddev start
  PG_PORT="$(ddev describe | grep -oE 'db:5432 -> 127\.0\.0\.1:[0-9]+' | head -n 1 | awk -F: '{print $NF}' || true)"
  if [ -n "$PG_PORT" ] && [ -f ".env" ]; then
    sed -i.bak -E "s|DATABASE_URL=postgresql\+asyncpg://db:db@127\.0\.0\.1:[0-9]+/db|DATABASE_URL=postgresql+asyncpg://db:db@127.0.0.1:${PG_PORT}/db|" .env
    rm -f .env.bak
    echo "[OK] Synced PostgreSQL port 127.0.0.1:${PG_PORT} into .env"
  fi
fi

.venv/bin/nvp init-db

if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  mkdir -p ~/.config/systemd/user
  cp deploy/systemd/nvp-watcher.service deploy/systemd/nvp-worker.service deploy/systemd/nvp-dashboard.service ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now nvp-watcher nvp-worker nvp-dashboard
  systemctl --user restart nvp-watcher nvp-worker nvp-dashboard
  echo "[OK] All 24/7 systemd services are running!"
else
  nohup .venv/bin/nvp watch --interval 30 > data/logs/watcher.out 2>&1 &
  nohup .venv/bin/arq publisher.queue.worker.WorkerSettings > data/logs/worker.out 2>&1 &
  nohup .venv/bin/nvp dashboard --host 127.0.0.1 --port 8787 > data/logs/dashboard.out 2>&1 &
  echo "[OK] Started background watcher, worker, and dashboard."
fi

echo ""
echo "Live Dashboard: http://127.0.0.1:8787"
