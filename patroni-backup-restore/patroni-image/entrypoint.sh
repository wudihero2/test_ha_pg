#!/bin/bash
# Keeps the container (or pod) alive while Patroni is stopped, so the PITR console can
# stop Patroni, swap the data directory and start Patroni again with plain `exec` calls.
#
#   $PGVOL/pitr.hold      present -> Patroni stays stopped
#   $PGVOL/pitr.request   present -> Patroni bootstraps with method "pitr" (pgBackRest restore)
#                         absent  -> method "initdb" (a fresh, empty cluster)
# Both files live on the data volume, outside the data directory, so they survive restarts.
set -u

if [[ $UID -ge 10000 ]]; then   # OpenShift-style random uid
    GID=$(id -g)
    sed -e "s/^postgres:x:[^:]*:[^:]*:/postgres:x:$UID:$GID:/" /etc/passwd > /tmp/passwd
    cat /tmp/passwd > /etc/passwd
    rm /tmp/passwd
fi

PGVOL=/home/postgres/pgdata
HOLD=$PGVOL/pitr.hold
REQ=$PGVOL/pitr.request
PIDFILE=/tmp/patroni.pid
TPL=${PATRONI_TEMPLATE:-/etc/patroni/patroni.yml.tpl}
CFG=/home/postgres/patroni.yml

mkdir -p "$PGVOL/pgroot" /tmp/pgbackrest
chmod 700 "$PGVOL/pgroot" 2>/dev/null || true

PID=
stop() {
    [[ -n "$PID" ]] && kill -TERM "$PID" 2>/dev/null && wait "$PID"
    exit 0
}
trap stop TERM INT

held=0
while true; do
    if [[ -e $HOLD ]]; then
        [[ $held == 0 ]] && echo "[entrypoint] $HOLD present: Patroni held stopped" && held=1
        sleep 1 &
        wait $!
        continue
    fi
    held=0
    if [[ -e $REQ ]]; then
        export BOOTSTRAP_METHOD=pitr
    else
        export BOOTSTRAP_METHOD=initdb
    fi
    envsubst < "$TPL" > "$CFG"
    echo "[entrypoint] starting Patroni (bootstrap method if needed: $BOOTSTRAP_METHOD)"
    patroni "$CFG" &
    PID=$!
    echo "$PID" > "$PIDFILE"
    wait "$PID"
    rc=$?
    PID=
    rm -f "$PIDFILE"
    echo "[entrypoint] Patroni exited rc=$rc"
    sleep 2 &
    wait $!
done
