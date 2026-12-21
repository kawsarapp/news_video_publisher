#!/usr/bin/env bash
set -euo pipefail

# One-command local setup after cloning from GitHub.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[OK] Created .env from .env.example (edit it with your API keys later)."
fi

mkdir -p data/inbox data/processing data/completed data/quarantine data/logs data/backups

if [ ! -d ".venv" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv .venv
    echo "[OK] Created Python virtual environment in .venv (via uv)"
  else
    python3 -m venv .venv || {
      rm -rf .venv
      echo "[ERROR] python3-venv is missing. Install 'uv' or run: sudo apt install python3.12-venv"
      exit 1
    }
    echo "[OK] Created Python virtual environment in .venv"
  fi
fi

if command -v uv >/dev/null 2>&1; then
  uv pip install --python .venv/bin/python -e ".[dev]"
else
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e ".[dev]"
fi

echo ""
echo "Setup complete!"
echo "Next steps:"
echo "  1. Start DDEV (PostgreSQL 16 + Redis 7): ddev start"
echo "  2. Initialize DB schema: .venv/bin/nvp init-db"
echo "  3. Check status: .venv/bin/nvp status"
