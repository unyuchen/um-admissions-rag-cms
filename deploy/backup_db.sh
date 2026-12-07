#!/usr/bin/env bash
# SQLite 在线无锁热备份脚本（保留最近 14 天备份，不中断线上问答）
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_FILE="${APP_DIR}/data/qa.db"
BACKUP_DIR="${APP_DIR}/backups"

if [[ ! -f "${DB_FILE}" ]]; then
  exit 0
fi

mkdir -p "${BACKUP_DIR}"
STAMP="$(date +%Y%m%d_%H%M%S)"
DEST="${BACKUP_DIR}/qa_${STAMP}.db"

python3 - "${DB_FILE}" "${DEST}" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=10.0)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY

gzip -f "${DEST}"
find "${BACKUP_DIR}" -name "qa_*.db.gz" -mtime +14 -delete
echo "[backup] Saved ${DEST}.gz"
