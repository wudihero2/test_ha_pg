#!/bin/bash
# Patroni custom bootstrap method "pitr": restore the data directory from pgBackRest.
# Only runs when the PITR console wrote $PGVOL/pitr.request. pgBackRest writes the recovery
# settings (restore_command, recovery_target_*, recovery.signal) and Patroni keeps them
# (keep_existing_recovery_conf), then waits until PostgreSQL promotes at the target.
#
# pitr.request (written by the console, one KEY=VALUE per line, values shell-quoted):
#   PITR_JOB=12  PITR_TYPE=time|immediate|latest  PITR_TARGET='2026-12-05 10:00:00+08'  PITR_SET=20261205-...F
set -euo pipefail

PGVOL=/home/postgres/pgdata
REQ=$PGVOL/pitr.request
ATTEMPTS=$PGVOL/pitr.attempts
DATA=${PATRONI_POSTGRESQL_DATA_DIR:-$PGVOL/pgroot/data}
STANZA=${PGBACKREST_STANZA:-main}

if [[ ! -f $REQ ]]; then
    echo "[pitr] no $REQ: refusing to restore" >&2
    exit 1
fi

PITR_JOB= PITR_TYPE= PITR_TARGET= PITR_SET=
# shellcheck disable=SC1090
source "$REQ"
LOG=$PGVOL/pitr-${PITR_JOB:-manual}.log

# Patroni retries a failed bootstrap forever; the console rolls back instead, so only one try.
n=$(( $(cat "$ATTEMPTS" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$ATTEMPTS"
if (( n > 1 )); then
    echo "[pitr] attempt $n: previous restore attempt failed, waiting for the console to roll back" | tee -a "$LOG" >&2
    exit 1
fi

args=(--stanza="$STANZA" --pg1-path="$DATA")
case "$PITR_TYPE" in
    time)      args+=(--type=time --target="$PITR_TARGET" --target-action=promote) ;;
    immediate) args+=(--type=immediate --set="$PITR_SET" --target-action=promote) ;;
    latest)    args+=(--type=default) ;;
    *) echo "[pitr] unknown PITR_TYPE=$PITR_TYPE" | tee -a "$LOG" >&2; exit 1 ;;
esac
[[ -n "$PITR_SET" && "$PITR_TYPE" != immediate ]] && args+=(--set="$PITR_SET")

mkdir -p "$DATA"
chmod 700 "$DATA"
{
    echo "[pitr] $(date -Is) restore start: pgbackrest ${args[*]} restore"
    pgbackrest "${args[@]}" --log-level-console=info restore
    echo "[pitr] $(date -Is) restore files done; PostgreSQL will now replay WAL up to the target"
} 2>&1 | tee -a "$LOG"
exit "${PIPESTATUS[0]}"
