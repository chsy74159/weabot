#!/usr/bin/env bash
set -euo pipefail
umask 077

WEABOT_DIR="${WEABOT_DIR:-/opt/weabot}"
BACKUP_DIR="${WEABOT_DIR}/backups"
mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

TS=$(date -u +%Y%m%d-%H%M%S)
for db in live.db strategies.db; do
  if [[ -f "${WEABOT_DIR}/data/${db}" ]]; then
    dest="${BACKUP_DIR}/${db%.db}_${TS}.db"
    sqlite3 "${WEABOT_DIR}/data/${db}" ".timeout 10000" ".backup '${dest}'"
    if ! sqlite3 "${dest}" "PRAGMA quick_check;" | grep -qx ok; then
      echo "[ERROR] SQLite backup integrity check failed for ${dest}" >&2
      rm -f "${dest}"
      exit 1
    fi
  fi
done

if [[ -f "${WEABOT_DIR}/data/runtime_config.json" ]]; then
  cp "${WEABOT_DIR}/data/runtime_config.json" "${BACKUP_DIR}/runtime_config_${TS}.json"
fi

find "${BACKUP_DIR}" -type f \( -name "*.db" -o -name "runtime_config_*.json" \) -mtime +14 -delete
