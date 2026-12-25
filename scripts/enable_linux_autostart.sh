#!/usr/bin/env bash
# Enable 24/7 Linux boot auto-start via systemd user services + loginctl linger (#5).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "${HOME}/.config/systemd/user"
cp "${ROOT_DIR}"/deploy/systemd/*.service "${ROOT_DIR}"/deploy/systemd/*.timer "${HOME}/.config/systemd/user/" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now nvp-watcher nvp-worker nvp-dashboard nvp-backup.timer
loginctl enable-linger "${USER}" || true
echo "[OK] Linux 24/7 boot auto-start enabled for user: ${USER}"
