#!/usr/bin/env bash
set -euo pipefail

# Automated compressed PostgreSQL backup (intended for cron/systemd + R2 archive).
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${ROOT_DIR}/data/backups"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/nvp_db_${TIMESTAMP}.sql.gz"
RETENTION_DAYS="${RETENTION_DAYS:-30}"

mkdir -p "$BACKUP_DIR"

if command -v ddev >/dev/null 2>&1 && (cd "$ROOT_DIR" && ddev describe >/dev/null 2>&1); then
  (cd "$ROOT_DIR" && ddev export-db --file="$OUT_FILE" --gzip)
else
  PG_URL="${DATABASE_URL:-postgresql://db:db@127.0.0.1:5432/db}"
  PG_URL="${PG_URL/postgresql+asyncpg:/postgresql:}"
  pg_dump "$PG_URL" | gzip -9 > "$OUT_FILE"
fi

echo "[OK] Backup created: $OUT_FILE"

# Upload offsite backup to Cloudflare R2 if configured
if [ -x "${ROOT_DIR}/.venv/bin/nvp" ]; then
  (cd "$ROOT_DIR" && .venv/bin/nvp upload-backup "$OUT_FILE") || echo "[WARN] R2 backup upload skipped or failed."
fi

# Prune old local backups
find "$BACKUP_DIR" -name "nvp_db_*.sql.gz" -type f -mtime +"$RETENTION_DAYS" -delete
echo "[OK] Pruned backups older than ${RETENTION_DAYS} days."
