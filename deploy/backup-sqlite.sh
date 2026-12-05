#!/usr/bin/env bash
set -euo pipefail

WEABOT_DIR="${WEABOT_DIR:-/opt/weabot}"
BACKUP_DIR="${WEABOT_DIR}/backups"
mkdir -p "${BACKUP_DIR}"

TS=$(date -u +%Y%m%d-%H%M%S)
for db in live.db strategies.db; do
  if [[ -f "${WEABOT_DIR}/data/${db}" ]]; then
    sqlite3 "${WEABOT_DIR}/data/${db}" ".timeout 10000" ".backup '${BACKUP_DIR}/${db%.db}_${TS}.db'"
  fi
done

find "${BACKUP_DIR}" -type f -name "*.db" -mtime +14 -delete
