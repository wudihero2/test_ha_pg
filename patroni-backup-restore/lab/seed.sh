#!/bin/bash
# Lab helper: full backup on the current leader + a table that gets one row every few seconds,
# so there is something to restore to.
#   ./seed.sh            full backup + start writer
#   ./seed.sh backup     another backup (TYPE=full|diff|incr, default incr)
#   ./seed.sh rows       show the last rows
#   CLUSTER=orders ./seed.sh ...   the second lab cluster (default patronidemo)
set -euo pipefail

CLUSTER=${CLUSTER:-patronidemo}
case "$CLUSTER" in
    patronidemo) NODES="pg1 pg2 pg3"; STANZA=main ;;
    orders)      NODES="ord1 ord2";   STANZA=orders ;;
    *) echo "unknown CLUSTER=$CLUSTER (patronidemo | orders)" >&2; exit 1 ;;
esac
WRITER=pitr-writer; [[ $CLUSTER != patronidemo ]] && WRITER=pitr-writer-$CLUSTER

leader() {
    for n in $NODES; do
        role=$(docker exec "$n" curl -s localhost:8008/patroni 2>/dev/null | sed -n 's/.*"role": *"\([a-z]*\)".*/\1/p')
        [[ $role == primary || $role == master ]] && { echo "$n"; return; }
    done
    echo "no leader" >&2; exit 1
}

L=$(leader)
case "${1:-seed}" in
    backup)
        docker exec "$L" pgbackrest --stanza=$STANZA --type="${TYPE:-incr}" --log-level-console=info backup ;;
    rows)
        docker exec "$L" psql -U postgres -c "select id, note, created_at from pitr_demo order by id desc limit 10" ;;
    seed)
        echo "leader: $L"
        docker exec "$L" pgbackrest --stanza=$STANZA --type=full --log-level-console=info backup
        docker exec "$L" psql -U postgres -c "create table if not exists pitr_demo (id bigserial primary key, note text default 'tick', created_at timestamptz default now())"
        # writer: one row every 5s through the primary service name (follows failover/restores)
        docker rm -f "$WRITER" >/dev/null 2>&1 || true
        docker run -d --name "$WRITER" -e NODES="$NODES" --network pitr-lab_default -e PGPASSWORD=postgres-lab \
            --entrypoint /bin/bash pitr-lab-patroni:18 -c '
            while true; do
              for h in $NODES; do
                psql -h $h -U postgres -tAc "insert into pitr_demo default values" >/dev/null 2>&1
              done
              sleep 5
            done' >/dev/null
        echo "writer started (container $WRITER)" ;;
esac
